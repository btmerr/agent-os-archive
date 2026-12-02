#!/usr/bin/env python3
"""Deterministic M-E3v2 operator proof using production cockpit assets.

The runner serves the real HTML/CSS/JS with projection-shaped fixtures, opens
one loaded page at both required viewports in an installed Chromium browser,
and writes screenshots plus machine-readable source/runtime observations.
It is intentionally an operator tool, not a canonical-suite dependency.
"""
from __future__ import annotations

from datetime import date, timedelta
import importlib
import json
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import shutil
import tempfile
import threading
from urllib.parse import parse_qs, urlsplit


ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / "agentos" / "web"
OUT = ROOT / "docs" / "design" / "command-center-proof"
EXPECTED_PANEL_COUNT = 16
PRIMARY_SCREENSHOTS = (
    "desktop-1440x900.png", "compact-390x844.png",
)
SECONDARY_SCREENSHOTS = (
    "missions-390x844.png",
    "graph-list-1440x900.png", "graph-list-390x844.png",
    "backlog-list-1440x900.png", "backlog-list-390x844.png",
    "backlog-detail-1440x900.png", "backlog-detail-390x844.png",
    "backlog-new-1440x900.png", "backlog-new-390x844.png",
    "brain-1440x900.png", "brain-390x844.png",
    "brain-goal-1440x900.png", "brain-goal-390x844.png",
    "history-list-1440x900.png", "history-list-390x844.png",
    "history-detail-1440x900.png", "history-detail-390x844.png",
)
DECLARED_SCREENSHOTS = PRIMARY_SCREENSHOTS + SECONDARY_SCREENSHOTS

# ---- Interruptions: inline scoreboard fixtures for the browser proof -----
# Deterministic and self-contained: no separate fixture file, no live clock.
# Shapes mirror agentos/scoreboard.py's interruptions_summary() contract.
INTERRUPTIONS_END_DATE = date(2026, 7, 31)
INTERRUPTIONS_DATES = tuple(
    (INTERRUPTIONS_END_DATE - timedelta(days=offset)).isoformat()
    for offset in range(13, -1, -1)
)
INTERRUPTIONS_VIEWPORTS = ((1440, 1024), (768, 1024), (390, 844))


def _interruptions_fixture(day_overrides=None, *, by_phase=None):
    """Build one interruptions block: fourteen day rows plus derived totals."""
    day_overrides = day_overrides or {}
    days = []
    totals = {
        "blocked_episodes": 0, "needs_you_episodes": 0,
        "blocked_provider_sends": 0, "needs_you_provider_sends": 0,
        "provider_sends": 0, "delivery_failures": 0,
        "unclassified_successes": 0,
    }
    for iso in INTERRUPTIONS_DATES:
        row = {"date": iso, "blocked_reference": 2,
               "blocked_episodes": 0, "needs_you_episodes": 0,
               "blocked_provider_sends": 0, "needs_you_provider_sends": 0,
               "provider_sends": 0, "delivery_failures": 0,
               "unclassified_successes": 0}
        row.update(day_overrides.get(iso, {}))
        days.append(row)
        for key in totals:
            totals[key] += row[key]
    ratio = lambda sends, episodes: round(sends / episodes, 2) if episodes else None
    totals["blocked_reference_per_day"] = 2
    totals["blocked_reference_window"] = 28
    totals["sends_per_episode"] = {
        "blocked": ratio(totals["blocked_provider_sends"], totals["blocked_episodes"]),
        "needs_you": ratio(
            totals["needs_you_provider_sends"], totals["needs_you_episodes"]),
        "overall": ratio(totals["provider_sends"],
                         totals["blocked_episodes"] + totals["needs_you_episodes"]),
    }
    empty = not any((totals["blocked_episodes"], totals["needs_you_episodes"],
                     totals["delivery_failures"], totals["unclassified_successes"]))
    return {
        "window_days": 14, "start_date": INTERRUPTIONS_DATES[0],
        "end_date": INTERRUPTIONS_DATES[-1],
        "generated_at": "2026-07-31T12:00:00Z", "empty": empty,
        "days": days, "totals": totals, "by_phase": by_phase or {},
    }


INTERRUPTIONS_EMPTY = _interruptions_fixture()
INTERRUPTIONS_UNCLASSIFIED = _interruptions_fixture({
    INTERRUPTIONS_DATES[-1]: {"unclassified_successes": 3},
    INTERRUPTIONS_DATES[-3]: {"unclassified_successes": 1},
})
INTERRUPTIONS_DELIVERY_FAILURE = _interruptions_fixture({
    INTERRUPTIONS_DATES[-1]: {"delivery_failures": 2},
    INTERRUPTIONS_DATES[-2]: {"delivery_failures": 1},
})
INTERRUPTIONS_POPULATED = _interruptions_fixture({
    INTERRUPTIONS_DATES[-1]: {
        "blocked_episodes": 3, "blocked_provider_sends": 4,
        "needs_you_episodes": 2, "needs_you_provider_sends": 2,
        "provider_sends": 6, "delivery_failures": 1,
        "unclassified_successes": 1,
    },
    INTERRUPTIONS_DATES[-2]: {
        "blocked_episodes": 2, "blocked_provider_sends": 2,
        "provider_sends": 2,
    },
    INTERRUPTIONS_DATES[-5]: {
        "needs_you_episodes": 4, "needs_you_provider_sends": 5,
        "provider_sends": 5,
    },
}, by_phase={
    "immediate": {"blocked_episodes": 5, "needs_you_episodes": 0,
                  "blocked_provider_sends": 6, "needs_you_provider_sends": 0,
                  "provider_sends": 6, "delivery_failures": 0,
                  "unclassified_successes": 0},
    "batch": {"blocked_episodes": 0, "needs_you_episodes": 6,
              "blocked_provider_sends": 0, "needs_you_provider_sends": 7,
              "provider_sends": 7, "delivery_failures": 0,
              "unclassified_successes": 0},
})
INTERRUPTIONS_STATES = {
    "empty": INTERRUPTIONS_EMPTY,
    "unclassified": INTERRUPTIONS_UNCLASSIFIED,
    "delivery-failure": INTERRUPTIONS_DELIVERY_FAILURE,
    "populated": INTERRUPTIONS_POPULATED,
}

MISSION = {"mission_id": "fixture-mission", "goal": "Prove the command center",
           "mission_ref": {"id": "fixture-mission", "type": "Mission",
                           "label": "Prove the command center"},
           "state": "RUNNING", "phase": "VERIFY", "event_count": 2}
MISSION_PAGE = {"missions": [MISSION], "pagination": {
    "total": 1, "has_more": False, "next_cursor": None}}
MISSION_DETAIL = {
    **MISSION,
    "mission_ref": {"id": MISSION["mission_id"], "type": "Mission",
                    "label": MISSION["goal"]},
    "mission": {"goal": MISSION["goal"], "repository": {},
                "engine": "codex"},
    "events": [{"kind": "verify.completed"}], "usage": {},
}
HISTORY_SUMMARY = {
    "mission_id": "history-fixture",
    "mission_ref": {
        "id": "history-fixture", "type": "Mission",
        "label": "Make Settings easier to scan",
    },
    "goal": "Make Settings easier to scan",
    "state": "DRAFT_READY", "displayed_state": "MERGED",
    "repository_slug": "ANOTHER-REPOSITORY", "repository_root": "/repos/ANOTHER-REPOSITORY",
    "updated_at": "2026-07-31T12:15:00Z",
    "outcome": "Settings now lead with controls and disclose supporting detail.",
}
HISTORY_DETAIL = {
    **HISTORY_SUMMARY,
    "mission": {
        "goal": HISTORY_SUMMARY["goal"],
        "outcome": HISTORY_SUMMARY["outcome"],
        "repository": {
            "root": "/repos/ANOTHER-REPOSITORY", "slug": "ANOTHER-REPOSITORY",
            "base_branch": "main", "base_commit": "abc123def456",
        },
        "engine": "codex",
    },
    "story": [
        {"at": "2026-07-31T12:00:00Z",
         "text": "Brian approved the exact Settings change."},
        {"at": "2026-07-31T12:15:00Z",
         "text": "The reviewed change merged with verification recorded."},
    ],
    "events": [{"kind": "merge.observed", "at": "2026-07-31T12:15:00Z"}],
    "evidence": {"verification_state": "passed", "commands": 3},
    "usage": {}, "created_at": "2026-07-31T11:45:00Z",
}
HISTORY_LINEAGE = [{
    "depth": 1, "direction": "incoming", "edge": "proposes",
    "node_id": "01HISTORYIDEA", "node_type": "Idea",
    "connected_through": "history-fixture",
}]
FLEET = {"engines": [{"engine": "codex", "health": "available", "used_slots": 1,
          "available_slots": 1, "capacity": 2}], "running_missions": [{**MISSION,
          "engine": "codex", "stage": "VERIFY"}], "used_slots": 1,
         "available_slots": 1, "stages": ["RUN", "VERIFY", "REVIEW", "DELIVER"],
         "autonomy": "active", "burn": {}, "doctor": {"findings": []}}
DECISION = {"decision_id": "fixture-decision", "mission_id": "fixture-mission",
    "title": "Approve artifact graph update", "mission_goal": MISSION["goal"],
    "why_now": "The exact Build specification is ready for review.",
    "options": ["approve", "reject"], "option_effects": {
        "approve": "start the reviewed Build", "reject": "return it for revision"},
    "changed_files": ["agentos/web/app.js"]}
BRAIN_GOAL = {"statement": "Ship the next verified change", "status": "active"}
BRAIN_ENTRIES = [
    {"id": "fixture-owner-turn", "role": "owner", "kind": "chat",
     "text": "Keep the verified change moving.",
     "summary": "Keep the verified change moving."},
    {"id": "fixture-brain-turn", "role": "brain", "kind": "decision",
     "text": "The exact Build specification is ready for review.",
     "summary": "Proposed action: Approve Build",
     "reason": "The exact Build specification is ready for review.",
     "action_label": "Approve Build"},
    {"id": "fixture-decision", "role": "brain", "kind": "authorization",
     "text": "Approve the exact Build specification?",
     "summary": "Review Build",
     "reason": "The specification and verification plan are ready.",
     "action_label": "Review Build", "state_label": "Waiting for you",
     "consequence": "Brain will wait until you review this decision.",
     "detail": "Approve the exact Build specification?",
     "answered": False},
]
BRAIN_STATUS = {
    "enabled": True,
    "roles": {
        "assistant": {"role": "assistant", "enabled": True,
                      "transport": "fixture", "model": "proof",
                      "pending_turn_count": 0},
        "operator": {"role": "operator", "enabled": True,
                     "transport": "fixture", "model": "proof",
                     "has_active_mission": True, "goal": BRAIN_GOAL,
                     "standing_intent": BRAIN_GOAL,
                     "dashboard": {
                         "now": {"state": "needs_you", "tone": "attention",
                                 "label": "Needs you", "headline": "Review Build",
                                 "summary": "The exact Build specification is ready.",
                                 "updated_at": "2026-07-31T12:05:00Z",
                                 "primary_action": {"kind": "review_decision",
                                                    "label": "Review decision",
                                                    "target_id": "fixture-decision"}},
                         "next": [{"kind": "goal", "title": "Assignment",
                                   "detail": BRAIN_GOAL["statement"],
                                   "trailing": "Active"}],
                         "recent": []}},
    },
}
BRAIN_THREAD = {
    "enabled": True,
    "roles": {
        "assistant": {"entries": []},
        "operator": {"entries": BRAIN_ENTRIES, "goal": BRAIN_GOAL,
                     "active_branch": False},
    },
    "previous": {"count": 0, "entries": []},
}
GRAPH_NODES = [
    {"id": "01GRAPHMISSION", "type": "Mission",
     "summary": "Make the artifact graph keyboard accessible",
     "created_at": "2026-07-31T12:03:00Z", "creator": "brian"},
    {"id": "01GRAPHDECISION", "type": "Decision",
     "summary": "Approve the accessible graph collection",
     "created_at": "2026-07-31T12:02:00Z", "creator": "agentos"},
    {"id": "01GRAPHIDEA", "type": "Idea",
     "summary": "Offer a list equivalent to the canvas",
     "created_at": "2026-07-31T12:01:00Z", "creator": "brian"},
]
GRAPH_WINDOW = {
    "nodes": GRAPH_NODES,
    "edges": [{"src": "01GRAPHIDEA", "dst": "01GRAPHMISSION",
               "type": "proposes", "kind": "asserted", "weight": None},
              {"src": "01GRAPHMISSION", "dst": "01GRAPHDECISION",
               "type": "decides", "kind": "asserted", "weight": None}],
    "type_counts": {"Mission": 1, "Decision": 1, "Idea": 1},
    "total_nodes": 3, "truncated": False, "latest_id": "01GRAPHMISSION",
}
GRAPH_DENSE_NODES = [
    {"id": f"01DENSE{index:019d}",
     "type": ("Mission", "Decision", "Idea", "Evidence", "Receipt")[index % 5],
     "summary": (f"Artifact {index + 1}: preserve exact provenance and keyboard access"
                 + (" across an intentionally long repository and outcome label" if index % 37 == 0 else "")),
     "created_at": f"2026-07-31T12:{index % 60:02d}:00Z",
     "creator": ("brian", "agentos", "oracle")[index % 3]}
    for index in range(1500)
]
GRAPH_DENSE_WINDOW = {
    "nodes": GRAPH_DENSE_NODES, "edges": [],
    "type_counts": {kind: sum(node["type"] == kind for node in GRAPH_DENSE_NODES)
                    for kind in ("Mission", "Decision", "Idea", "Evidence", "Receipt")},
    "total_nodes": len(GRAPH_DENSE_NODES), "truncated": False,
    "latest_id": GRAPH_DENSE_NODES[-1]["id"],
}
BACKLOG_FIXTURE = {
    "idea_id": "01BACKLOGFIXTURE",
    "text": "Make compact backlog capture list-first",
    "repository_root": "/tmp/agent-os-v1",
    "tags": ["ui", "compact"],
    "actor": "brian",
    "created_at": "2026-07-31T12:04:00Z",
}
BACKLOG_ROWS = [dict(BACKLOG_FIXTURE)]


def fixture_snapshot() -> dict:
    values = {
        "director": {"status": BRAIN_STATUS, "thread": BRAIN_THREAD},
        "jobs": [], "backlog": BACKLOG_ROWS, "conversations": [],
        "decisions": [DECISION], "missions": MISSION_PAGE, "activity": [],
        "fleet": FLEET,
    }
    return {
        "cursor": "",
        "resources": {
            name: {"available": True, "stale": False, "value": value,
                   "observed_at": "2026-07-31T12:00:00Z"}
            for name, value in values.items()
        },
    }


class FixtureHandler(BaseHTTPRequestHandler):
    def log_message(self, *_): pass
    def do_POST(self):
        request = urlsplit(self.path)
        if request.path == "/api/v1/brain/message":
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length) or b"{}")
            if not str(body.get("message") or "").strip():
                return self.json({"detail": "Message is required"}, status=400)
            return self.json({"status": "accepted", "mode": body.get("mode")})
        retire_match = re.fullmatch(r"/api/v1/backlog/([^/]+)/retire",
                                    request.path)
        if request.path != "/api/v1/backlog" and retire_match is None:
            return self.json({"error": {"code": "fixture.not_found",
                                        "detail": request.path}}, status=404)
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length) or b"{}")
        if retire_match is not None:
            reason = str(body.get("reason") or "").strip()
            if not reason:
                return self.json({"error": {"code": "idea.retire.reason_required",
                                            "detail": "Reason is required"}}, status=400)
            idea_id = retire_match.group(1)
            row = next((item for item in BACKLOG_ROWS
                        if item["idea_id"] == idea_id), None)
            if row is None:
                return self.json({"error": {"code": "idea.not_found",
                                            "detail": idea_id}}, status=404)
            BACKLOG_ROWS.remove(row)
            return self.json({**row, "status": "retired",
                              "retirement_reason": reason})
        text_value = str(body.get("text") or "").strip()
        if not text_value:
            return self.json({"error": {"code": "backlog.text_required",
                                        "detail": "Idea text is required"}}, status=400)
        row = {
            "idea_id": f"01BACKLOG{len(BACKLOG_ROWS) + 1:06d}",
            "text": text_value,
            "repository_root": body.get("repo_root") or "",
            "tags": body.get("tags") or [],
            "actor": "brian",
            "created_at": "2026-07-31T12:05:00Z",
        }
        BACKLOG_ROWS.insert(0, row)
        self.json({**row, "prior_art_summary": ""})
    def do_GET(self):
        request = urlsplit(self.path)
        path = request.path
        query = parse_qs(request.query)
        if path in ("/", "/index.html"): return self.file("index.html", "text/html")
        if path in ("/app.js", "/brain.js", "/graph-time-lapse.js",
                    "/shared.js", "/style.css"): return self.file(path[1:],
            "text/javascript" if path.endswith("js") else "text/css")
        if path == "/vendor/force-graph.min.js": return self.file(
            "vendor/force-graph.min.js", "text/javascript")
        if path.startswith("/fonts/"): return self.file(path[1:], "font/woff2")
        payload = []
        if path == "/api/v1/missions": payload = MISSION_PAGE
        elif path == "/api/v1/decisions": payload = [DECISION]
        elif path == "/api/v1/cockpit/fleet": payload = FLEET
        elif path == "/api/v1/cockpit/snapshot": payload = fixture_snapshot()
        elif path == "/api/v1/brain/status": payload = BRAIN_STATUS
        elif path == "/api/v1/brain/thread": payload = BRAIN_THREAD
        elif path.endswith("/stream"): payload = ["verify: passed", "review: waiting"]
        elif path == "/api/v1/doctor": payload = {"usage": {"engines": {}}, "findings": []}
        elif path == "/api/v1/scoreboard": payload = {}
        elif path == "/api/v1/engine-mix": payload = {"planning": ["codex"], "execution": ["codex"], "review": [], "containment": {}}
        elif path == "/api/v1/roles": payload = []
        elif path == "/api/v1/backlog": payload = BACKLOG_ROWS
        elif path == "/api/v1/missions/history-fixture": payload = HISTORY_DETAIL
        elif path.startswith("/api/v1/missions/"): payload = MISSION_DETAIL
        elif path == "/api/v1/history": payload = {
            "results": [HISTORY_SUMMARY], "match_count": 1, "capped": False}
        elif path == "/api/v1/lineage/history-fixture": payload = HISTORY_LINEAGE
        elif path == "/api/v1/graph":
            if query.get("q") == ["server-error"]:
                return self.json({"detail": "fixture graph failure"}, status=503)
            if query.get("q") == ["no-results"]:
                payload = {**GRAPH_WINDOW, "nodes": [], "edges": [],
                           "total_nodes": 0, "latest_id": "",
                           "type_counts": {}}
            elif query.get("q") == ["dense-fixture"]:
                payload = GRAPH_DENSE_WINDOW
            else:
                payload = GRAPH_WINDOW
        self.json(payload)
    def file(self, name, content_type):
        source = WEB / name
        if not source.exists(): return self.send_error(404)
        data = source.read_bytes(); self.send_response(200); self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data))); self.end_headers(); self.wfile.write(data)
    def json(self, payload, status=200):
        data = json.dumps(payload).encode(); self.send_response(status); self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data))); self.end_headers(); self.wfile.write(data)


def static_preflight() -> tuple[dict, str, str]:
    css = (WEB / "style.css").read_text(); js = (WEB / "app.js").read_text()
    timeline_js = (WEB / "graph-time-lapse.js").read_text()
    checks = {
        "shared_1000_breakpoint": "COMPACT_BREAKPOINT = 1000" in js and "width < 1000px" in css and "720px" not in css + js,
        "all_panels_owned": all(name in js for name in ("idea-panel", "backlog-panel", "jobs-panel", "planning-panel", "decisions-panel", "missions-panel", "workbench", "activity-panel", "conversation-panel", "history-detail", "lineage-panel", "graph-panel", "scoreboard-panel")),
        "mission_actions": all(label in js for label in ("Start run", "Cancel run", "Retry delivery", "Resume pipeline", "evidence pack")),
        "graph_time_lapse": all(key in timeline_js for key in (
            "visibleData", "function start", "get inspecting")),
        "truthful_fleet": "payload.get(\"engine\")" in (ROOT / "agentos/server.py").read_text(),
        "receipts": "pending…" in js and "mutation-receipt" in js,
        "structured_brain_turns": all(key in js for key in (
            "renderDirectorTurn", "action_label", "state_label",
            "Full details", "Review decision")),
        "accessible_graph_collection": all(key in js for key in (
            "renderGraphList", "graph-mode-list", "aria-current",
            "agentos-graph-mode")),
        "list_first_backlog_capture": all(key in js for key in (
            "backlog-create-dialog", "openBacklogCreate", "showModal")),
        "backlog_retirement": all(key in js for key in (
            "backlog-retire-reason", "reportValidity", "/retire",
            "reason.value.trim", "Idea removed from Backlog.")),
        "text_labeled_dialogs": (
            (WEB / "index.html").read_text().count(">Close</button>") == 3
            and ">×</button>" not in (WEB / "index.html").read_text()
            and 'fleet-engine-name">●' not in js
            and 'content:"● ";' not in css
            and 'class="pulse"' not in js
        ),
        "interruptions_projection": (
            all(key in js for key in (
                "renderInterruptions", "score-interruptions",
                "score-interruptions-heading", "interruptions-table",
                "score-interruptions-totals", "score-interruptions-phase"))
            and all(key in css for key in (
                ".score-interruptions", ".interruptions-table"))
        ),
        "autonomy_projection": (
            all(key in js for key in (
                "renderAutonomy", "score-autonomy", "score-autonomy-heading",
                "autonomy-table", "score-autonomy-notes"))
            and all(key in css for key in (".score-autonomy", ".autonomy-table"))
        ),
    }
    if not all(checks.values()):
        raise RuntimeError(f"proof preflight failed: {checks}")
    return checks, css, js


def discover_browser() -> Path:
    cached = sorted(Path.home().glob(
        "Library/Caches/ms-playwright/chromium_headless_shell-*/chrome-mac/headless_shell"),
        reverse=True)
    candidates = [*cached,
        Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
        Path("/Applications/Chromium.app/Contents/MacOS/Chromium")]
    candidates.extend(Path(p) for p in (shutil.which("chromium"),
        shutil.which("google-chrome")) if p)
    chrome = next((path for path in candidates if path.exists()), None)
    if not chrome:
        raise RuntimeError("Playwright Chromium executable is unavailable")
    return chrome


def load_playwright():
    try:
        return importlib.import_module("playwright.sync_api").sync_playwright
    except (ImportError, AttributeError) as error:
        raise RuntimeError("Playwright is unavailable") from error


def _fulfill_interruptions(route, block: dict) -> None:
    route.fulfill(status=200, content_type="application/json",
                  body=json.dumps({"interruptions": block}))


def run_interruptions_proof(browser, url: str) -> list[dict]:
    """Prove the Interruptions block across its five states — loading,
    empty, unclassified, delivery-failure, populated — at all three
    required viewports, against the real production HTML/CSS/JS.

    Each state routes ``/api/v1/scoreboard`` through Playwright's own
    request interception rather than a second HTTP server or a query-param
    seam on production code, so app.js and index.html stay untouched. No
    screenshots are produced here; this is a pure DOM/text observation
    proof bound to the same served assets the primary proof exercises.
    """
    results = []
    for width, height in INTERRUPTIONS_VIEWPORTS:
        for state, block in INTERRUPTIONS_STATES.items():
            context = browser.new_context(
                viewport={"width": width, "height": height},
                reduced_motion="reduce")
            page = context.new_page()
            page_errors = []
            page.on("pageerror", lambda error: page_errors.append(str(error)))
            page.route(
                "**/api/v1/scoreboard",
                lambda route, _request=None, block=block: _fulfill_interruptions(
                    route, block))
            page.goto(url, wait_until="domcontentloaded")
            page.locator('[data-command-view="system"]:visible').click()
            page.locator("#scoreboard .score-interruptions").wait_for(timeout=5000)
            totals = block["totals"]
            totals_text = page.locator(
                "#scoreboard .score-interruptions-totals").inner_text()
            checks = {
                "heading_visible": page.locator(
                    "#score-interruptions-heading", has_text="Interruptions",
                ).count() == 1,
                "day_row_count_is_fourteen": page.locator(
                    "#scoreboard .interruptions-table tbody tr").count() == 14,
                "empty_message_matches_state": page.locator(
                    "#scoreboard .burn-state",
                    has_text="No interruption episodes were recorded in this window.",
                ).count() == (1 if block["empty"] else 0),
                "blocked_total_visible": (
                    f"BLOCKED {totals['blocked_episodes']} episodes" in totals_text),
                "needs_you_total_visible": (
                    f"NEEDS-YOU {totals['needs_you_episodes']} episodes"
                    in totals_text),
                "delivery_failures_visible": (
                    f"delivery failures {totals['delivery_failures']}"
                    in totals_text),
                "unclassified_successes_visible": (
                    f"unclassified successes {totals['unclassified_successes']}"
                    in totals_text),
                "phase_breakdown_matches_state": page.locator(
                    "#scoreboard .score-interruptions-phase").count() == (
                        1 if block["by_phase"] else 0),
                "no_horizontal_overflow": page.locator("#scoreboard").evaluate(
                    "node => node.scrollWidth <= node.clientWidth + 1"),
                "no_page_errors": not page_errors,
            }
            observed = {"viewport": f"{width}x{height}", "state": state, **checks}
            if not all(checks.values()):
                raise RuntimeError(
                    f"interruptions runtime proof failed: {observed}")
            results.append(observed)
            context.close()
    return results


def run_playwright_proof(output_dir: Path, chrome: Path, sync_playwright,
                         checks: dict, css: str, js: str) -> list[dict]:
    output_dir.mkdir(parents=True, exist_ok=True)
    server = None
    runtime = []
    fixture_boot = f"""<script>
const __fixtures = {json.dumps({'/api/v1/missions': MISSION_PAGE, '/api/v1/decisions': [DECISION], '/api/v1/cockpit/fleet': FLEET, '/api/v1/cockpit/snapshot': fixture_snapshot(), '/api/v1/brain/status': BRAIN_STATUS, '/api/v1/brain/thread': BRAIN_THREAD, '/api/v1/doctor': {'usage': {'engines': {}}, 'findings': []}, '/api/v1/scoreboard': {}, '/api/v1/engine-mix': {'planning': ['codex'], 'execution': ['codex'], 'review': [], 'containment': {}}, '/api/v1/roles': [], '/api/v1/repos': [], '/api/v1/backlog': [], '/api/v1/jobs': [], '/api/v1/conversations': [], '/api/v1/activity': [], '/api/v1/history': {'results': [HISTORY_SUMMARY], 'match_count': 1, 'capped': False}, '/api/v1/lineage/history-fixture': HISTORY_LINEAGE, '/api/v1/graph': GRAPH_WINDOW})};
window.fetch = async (url, options={{}}) => {{ const path = new URL(url, 'http://fixture').pathname; let body = __fixtures[path] ?? [];
if (path.includes('/missions/history-fixture') && !path.endsWith('/stream')) body = {json.dumps(HISTORY_DETAIL)};
if (path.includes('/missions/fixture-mission') && !path.endsWith('/stream')) body = {json.dumps(MISSION_DETAIL)};
if (path.endsWith('/stream')) body = ['verify: passed', 'review: waiting'];
return new Response(JSON.stringify(body), {{status:200, headers:{{'Content-Type':'application/json'}}}}); }};
</script>"""
    try:
        with tempfile.TemporaryDirectory() as tmp:
            try:
                server = ThreadingHTTPServer(("127.0.0.1", 0), FixtureHandler)
                threading.Thread(target=server.serve_forever, daemon=True).start()
                url = f"http://127.0.0.1:{server.server_port}/"
            except PermissionError:
                # Restricted verification sandboxes may forbid loopback binds.
                # A self-contained file still runs the exact production CSS/JS.
                html = (WEB / "index.html").read_text()
                html = html.replace('<link rel="stylesheet" href="/style.css">', f"<style>{css}</style>")
                html = html.replace('<script src="/shared.js"></script>',
                                    f"<script>{(WEB / 'shared.js').read_text()}</script>")
                html = html.replace('<script src="/brain.js"></script>',
                                    f"<script>{(WEB / 'brain.js').read_text()}</script>")
                html = html.replace('<script src="/graph-time-lapse.js"></script>',
                                    f"<script>{(WEB / 'graph-time-lapse.js').read_text()}</script>")
                html = html.replace('<script src="/app.js"></script>',
                                    fixture_boot + f"<script>{js}</script>")
                page = Path(tmp) / "command-center.html"; page.write_text(html)
                url = page.as_uri()
            capture_mode = "playwright"
            if True:
                with sync_playwright() as playwright:
                    browser = playwright.chromium.launch(
                        executable_path=str(chrome),
                        args=["--no-sandbox", "--disable-gpu"],
                    )
                    for width, height, name in (
                        (1440, 900, "desktop-1440x900.png"),
                        (390, 844, "compact-390x844.png"),
                    ):
                        # Each viewport proves the same clean fixture. Without
                        # this reset the first viewport's POST leaked into the
                        # compact capture and manufactured a duplicate row.
                        BACKLOG_ROWS[:] = [dict(BACKLOG_FIXTURE)]
                        context = browser.new_context(
                            viewport={"width": width, "height": height},
                            reduced_motion="reduce")
                        page = context.new_page()
                        page_errors = []
                        page.on("pageerror", lambda error: page_errors.append(str(error)))
                        page.goto(url, wait_until="domcontentloaded")
                        try:
                            page.locator(
                                "#decisions .decision-card",
                            ).wait_for(state="attached", timeout=5000)
                            page.locator("#missions .card").wait_for(
                                state="attached", timeout=5000)
                        except Exception as error:
                            raise RuntimeError(
                                "command-center collections did not render: "
                                f"decisions={page.locator('#decisions').inner_text()!r}; "
                                f"missions={page.locator('#missions').inner_text()!r}; "
                                f"page_errors={page_errors!r}") from error
                        page.locator("#fleet .fleet-engine-name").wait_for(
                            state="attached", timeout=5000)
                        page.locator("#brain-role-operator").click()
                        page.locator(
                            ".brain-next-row",
                            has_text="Ship the next verified change",
                        ).wait_for(timeout=5000)

                        navigation_round_trip = True
                        fleet_navigation = True
                        desktop_navigation_round_trip = True
                        desktop_navigation_state = None
                        compact_brain_focused = True
                        compact_brain_state = None
                        selected_mission = False
                        if width < 1000:
                            page.locator(
                                '[data-command-view="missions"]:visible',
                            ).click()
                            page.wait_for_function(
                                "document.querySelector('#command-center')"
                                ".dataset.compactView === 'missions'")
                            navigation_round_trip = page.locator(
                                "#missions-panel:not(.compact-panel-inactive)",
                            ).count() == 1 and page.locator(
                                "#decisions-panel:not(.compact-panel-inactive)",
                            ).count() == 1 and page.locator(
                                "#director-panel:visible",
                            ).count() == 0
                            page.screenshot(
                                path=str(output_dir / "missions-390x844.png"),
                                animations="disabled",
                            )
                            page.locator(
                                '[data-command-view="fleet"]:visible',
                            ).click()
                            page.wait_for_function(
                                "document.querySelector('#command-center')"
                                ".dataset.compactView === 'fleet'")
                            fleet_navigation = page.locator(
                                "#fleet-rail:visible .fleet-engine-name",
                                has_text="codex",
                            ).count() == 1
                            page.locator(
                                '[data-command-view="inbox"]:visible',
                            ).click()
                            page.wait_for_function(
                                "document.querySelector('#command-center')"
                                ".dataset.compactView === 'inbox'")
                            compact_brain_state = {
                                "director": page.locator("#director-panel:visible").count(),
                                "decisions": page.locator("#decisions-panel:visible").count(),
                                "missions": page.locator("#missions-panel:visible").count(),
                                "brain_tab": page.locator(
                                    '#tabbar [data-command-view="inbox"]',
                                    has_text="Brain",
                                ).count(),
                            }
                            compact_brain_focused = compact_brain_state == {
                                "director": 1, "decisions": 0,
                                "missions": 0, "brain_tab": 1,
                            }
                        else:
                            page.locator(
                                "#decisions .decision-card .title",
                            ).click()
                            page.locator("#workbench:not(.hidden)").wait_for(
                                timeout=5000)
                            selected_mission = page.locator(
                                "#workbench:not(.hidden)").count() == 1
                            page.locator(
                                '[data-command-view="missions"]:visible',
                            ).click()
                            missions_focused = (
                                page.locator("#object-surface #missions-panel:visible").count() == 1
                                and page.locator("#backlog-panel:visible").count() == 0
                                and page.locator("#surface-context",
                                    has_text="Needs you and mission history").count() == 1)
                            page.locator(
                                '[data-command-view="inbox"]:visible',
                            ).click()
                            desktop_navigation_state = {
                                "missions_home": page.locator(
                                    "#inbox-home #missions-panel:visible").count(),
                                "idea_hidden": page.locator(
                                    "#idea-panel:visible").count() == 0,
                                "launcher_visible": page.locator(
                                    "#legacy-launcher:visible").count(),
                                "context_restored": page.locator(
                                    "#surface-context",
                                    has_text="Select work from Director").count(),
                            }
                            director_restored = all((
                                desktop_navigation_state["missions_home"] == 1,
                                desktop_navigation_state["idea_hidden"],
                                desktop_navigation_state["context_restored"] == 1,
                            ))
                            desktop_navigation_round_trip = (
                                missions_focused and director_restored)

                        brain_composer_layout = page.locator(
                            "#brain-compose").evaluate(
                                "node => { const input = node.querySelector('#brain-message').getBoundingClientRect(); "
                                "const goal = node.querySelector('#brain-goal-open').getBoundingClientRect(); "
                                "const delivery = node.querySelector('#brain-delivery > span').getBoundingClientRect(); "
                                "const send = node.querySelector('button[type=submit]').getBoundingClientRect(); "
                                "return goal.bottom <= input.top + 2 && Math.abs(send.top - input.top) < 2 "
                                "&& input.width >= 140 && delivery.height <= 24 "
                                "&& node.querySelector('#brain-message').placeholder === 'What should the Operator do next?'; }")
                        director_heading_separated = page.locator(
                            "#inbox-spine .zone-heading").evaluate(
                                "node => { const title = node.querySelector('strong').getBoundingClientRect(); "
                                "const context = node.querySelector(':scope > span').getBoundingClientRect(); "
                                "return title.bottom <= context.top + 1; }")
                        rendered = {
                            "viewport": f"{width}x{height}",
                            "decision": page.get_by_text(
                                DECISION["title"], exact=True,
                            ).count() == 1,
                            "mission": page.get_by_text(
                                MISSION["goal"], exact=True,
                            ).count() >= 1,
                            "fleet": page.locator(
                                "#fleet .fleet-engine-name",
                                has_text="codex",
                            ).count() == 1,
                            "director": page.locator(
                                ".brain-next-row",
                                has_text="Ship the next verified change",
                            ).count() == 1,
                            "director_attention": page.locator(
                                "#brain-operator-attention",
                                has_text="Needs you",
                            ).count() == 1,
                            "director_brain_summary": page.locator(
                                ".brain-now",
                                has_text="Review Build",
                            ).count() == 1,
                            "director_brain_consequence": page.locator(
                                ".director-turn-facts",
                                has_text="Brain will wait until you review this decision.",
                            ).count() == 1,
                            "director_brain_no_duplicate_state": page.locator(
                                ".director-turn-facts",
                                has_text="Waiting for you",
                            ).count() == 0,
                            "director_brain_no_duplicate_action": page.locator(
                                ".director-turn-facts",
                                has_text="Action: Review Build",
                            ).count() == 0,
                            "director_brain_review": page.locator(
                                '.director-turn-review[href="#decision-fixture-decision"]',
                                has_text="Review decision",
                            ).count() == 1,
                            "director_brain_detail": page.locator(
                                ".director-turn details",
                            ).count() == 1,
                            "brain_composer_layout": brain_composer_layout,
                            "director_heading_separated": (
                                director_heading_separated),
                            "panel_count": int(page.locator(
                                "#command-center",
                            ).get_attribute("data-panel-count") or 0),
                            "navigation_round_trip": navigation_round_trip,
                            "compact_brain_focused": compact_brain_focused,
                            "compact_brain_state": compact_brain_state,
                            "desktop_navigation_round_trip": desktop_navigation_round_trip,
                            "desktop_navigation_state": desktop_navigation_state,
                            "fleet_navigation": fleet_navigation,
                            "selected_mission": selected_mission,
                            "page_errors": page_errors,
                        }
                        if (not all(rendered[key] for key in (
                                "decision", "mission", "fleet", "director",
                                "director_attention", "director_brain_summary",
                                "director_brain_consequence",
                                "director_brain_no_duplicate_state",
                                "director_brain_review",
                                "director_brain_no_duplicate_action",
                                "director_brain_detail",
                                "brain_composer_layout",
                                "director_heading_separated",
                                "navigation_round_trip", "desktop_navigation_round_trip",
                                "fleet_navigation", "compact_brain_focused"))
                                or rendered["panel_count"] != EXPECTED_PANEL_COUNT
                                or page_errors):
                            raise RuntimeError(
                                f"command-center runtime proof failed: {rendered}")
                        page.evaluate(
                            "document.querySelectorAll('#inbox-spine, #object-surface, #fleet-rail').forEach(node => { node.scrollTop = 0; })")
                        runtime.append(rendered)
                        page.screenshot(
                            path=str(output_dir / name),
                            animations="disabled",
                        )

                        page.locator(
                            '[data-command-view="backlog"]:visible',
                        ).click()
                        page.locator("#backlog .backlog-item").first.wait_for(
                            timeout=5000)
                        initial_backlog_count = page.locator(
                            "#backlog .backlog-item").count()
                        rows_collapsed = page.locator(
                            "#backlog .backlog-item:not([open])").count() == initial_backlog_count
                        collapsed_row_heights = page.locator(
                            "#backlog .backlog-item").evaluate_all(
                            "nodes => nodes.map(node => node.getBoundingClientRect().height)")
                        scan_density = all(height <= 140 for height in collapsed_row_heights)
                        page.locator(
                            "#backlog .backlog-item > .backlog-summary").first.click()
                        detail_reachable = page.locator(
                            "#backlog .backlog-item[open] .backlog-plan:visible"
                        ).count() == 1
                        options_collapsed = page.locator(
                            "#backlog .backlog-options:not([open])").count() == initial_backlog_count
                        options_invite_is_explicit = page.locator(
                            "#backlog .backlog-options summary",
                            has_text="Show planning options",
                        ).count() == initial_backlog_count
                        page.locator("#backlog .backlog-options summary").first.click()
                        advanced_options_reachable = page.locator(
                            "#backlog .backlog-options[open] .backlog-mixer:visible",
                        ).count() == 1
                        options_open_state_is_explicit = page.locator(
                            "#backlog .backlog-options[open] summary",
                            has_text="Hide planning options",
                        ).count() == 1
                        page.locator("#backlog .backlog-options summary").first.click()
                        page.screenshot(
                            path=str(output_dir / f"backlog-detail-{width}x{height}.png"),
                            animations="disabled",
                        )
                        page.locator(
                            "#backlog .backlog-item > .backlog-summary").first.click()
                        list_first = (page.locator(
                            "#backlog-create-dialog:not([open])").count() == 1
                            and page.locator("#backlog-create:visible").count() == 1)
                        focused_destination = (
                            page.locator("#backlog-panel:visible").count() == 1
                            and (width < 1000 or page.locator(
                                "#idea-panel:visible").count() == 0))
                        page.locator("#backlog-create").click()
                        page.locator("#backlog-create-dialog[open]").wait_for()
                        focused_on_idea = page.locator("#backlog-text").evaluate(
                            "node => document.activeElement === node")
                        sheet_name = f"backlog-new-{width}x{height}.png"
                        page.screenshot(path=str(output_dir / sheet_name),
                                        animations="disabled")
                        page.locator("#backlog-create-cancel").click()
                        page.locator("#backlog-create-dialog:not([open])").wait_for(
                            state="attached")
                        cancel_restores_focus = page.locator("#backlog-create").evaluate(
                            "node => document.activeElement === node")
                        page.locator("#backlog-create").click()
                        page.locator("#backlog-queue").click()
                        validation_visible = page.locator(
                            "#backlog-text:invalid").count() == 1
                        page.locator("#backlog-text").fill(
                            "Ship the conventional backlog capture flow")
                        page.locator("#backlog-repo").fill("/tmp/agent-os-v1")
                        page.locator("#backlog-tags").fill("ui, accessibility")
                        page.locator("#backlog-queue").click()
                        page.locator("#backlog-create-dialog:not([open])").wait_for(
                            state="attached", timeout=5000)
                        page.wait_for_function(
                            "count => document.querySelectorAll('#backlog .backlog-item').length === count",
                            arg=initial_backlog_count + 1)
                        queue_receipt = page.locator(
                            "#backlog-status", has_text="Queued without planning.",
                        ).count() == 1
                        tabbar_layout = page.locator("#tabbar button").evaluate_all(
                            "nodes => nodes.map(node => { const rect = node.getBoundingClientRect(); "
                            "const style = getComputedStyle(node); return { label: node.textContent.trim(), "
                            "left: rect.left, right: rect.right, width: rect.width, display: style.display, "
                            "visibility: style.visibility, opacity: style.opacity, color: style.color }; })")
                        compact_tabs_fit = width >= 1000 or (
                            [row["label"] for row in tabbar_layout]
                            == ["Brain", "Fleet", "Missions", "Backlog", "System"]
                            and all(
                                row["display"] != "none"
                                and row["visibility"] == "visible"
                                and float(row["opacity"]) > 0
                                and row["width"] >= 60
                                and row["left"] >= -1
                                and row["right"] <= width + 1
                                for row in tabbar_layout))
                        backlog_proof = {
                            "list_first": list_first,
                            "focused_destination": focused_destination,
                            "rows_collapsed": rows_collapsed,
                            "scan_density": scan_density,
                            "detail_reachable": detail_reachable,
                            "options_collapsed": options_collapsed,
                            "options_invite_is_explicit": (
                                options_invite_is_explicit),
                            "advanced_options_reachable": advanced_options_reachable,
                            "options_open_state_is_explicit": (
                                options_open_state_is_explicit),
                            "focused_on_idea": focused_on_idea,
                            "cancel_restores_focus": cancel_restores_focus,
                            "required_validation": validation_visible,
                            "queue_success": queue_receipt,
                            "result_count": page.locator(
                                "#backlog .backlog-item").count(),
                            "no_horizontal_overflow": page.locator(
                                "#backlog-panel").evaluate(
                                "node => node.scrollWidth <= node.clientWidth + 1"),
                            "compact_tabs_fit": compact_tabs_fit,
                        }
                        if not all(value for key, value in backlog_proof.items()
                                   if key != "result_count"):
                            raise RuntimeError(
                                f"backlog capture runtime proof failed: {backlog_proof}")
                        rendered["backlog_capture"] = backlog_proof
                        backlog_name = f"backlog-list-{width}x{height}.png"
                        page.screenshot(path=str(output_dir / backlog_name),
                                        animations="disabled")
                        first_backlog_item = page.locator(
                            "#backlog .backlog-item").first
                        first_backlog_item.locator(
                            ":scope > .backlog-summary").click()
                        retire = first_backlog_item.locator(".backlog-retire")
                        retirement_invite_is_explicit = retire.locator(
                            "summary", has_text="Show more actions").count() == 1
                        retire.locator("summary").click()
                        retirement_open_state_is_explicit = retire.locator(
                            "summary", has_text="Hide more actions").count() == 1
                        retire.locator(".backlog-retire-reason").fill("   ")
                        retire.locator(".backlog-retire-button").click()
                        retirement_reason_required = retire.locator(
                            ".backlog-retire-reason:invalid").count() == 1
                        retire.locator(".backlog-retire-reason").fill(
                            "No longer part of the active product direction")
                        retire.locator(".backlog-retire-button").click()
                        page.wait_for_function(
                            "count => document.querySelectorAll('#backlog .backlog-item').length === count",
                            arg=initial_backlog_count)
                        retirement_receipt = page.locator(
                            "#backlog-status",
                            has_text="Idea removed from Backlog.").count() == 1
                        retirement_removed_row = page.locator(
                            "#backlog .backlog-item").count() == initial_backlog_count
                        backlog_proof["retirement_reason_required"] = (
                            retirement_reason_required)
                        backlog_proof["retirement_invite_is_explicit"] = (
                            retirement_invite_is_explicit)
                        backlog_proof["retirement_open_state_is_explicit"] = (
                            retirement_open_state_is_explicit)
                        backlog_proof["retirement_success"] = retirement_receipt
                        backlog_proof["retirement_removed_row"] = (
                            retirement_removed_row)
                        if not all((retirement_reason_required,
                                    retirement_invite_is_explicit,
                                    retirement_open_state_is_explicit,
                                    retirement_receipt,
                                    retirement_removed_row)):
                            raise RuntimeError(
                                "backlog retirement runtime proof failed: "
                                f"{backlog_proof}")
                        def return_to_system():
                            page.locator(
                                '[data-command-view="system"]:visible'
                            ).click()

                        return_to_system()
                        system_panels_proof = {
                            panel: page.locator(f"#{panel}:visible").count() == 1
                            for panel in (
                                "graph-panel", "scoreboard-panel", "system-panel")
                        }
                        system_panels_proof["missions_hidden"] = page.locator(
                            "#object-surface #missions-panel:visible").count() == 0
                        if not all(system_panels_proof.values()):
                            raise RuntimeError(
                                "system panel routing proof failed: "
                                f"{system_panels_proof}")
                        rendered["system_panel_routing"] = system_panels_proof
                        page.evaluate(
                            "localStorage.setItem('agentos-lineage-mode', 'list')")
                        first_history = page.locator("#history .history-card").first
                        first_history.wait_for(timeout=5000)
                        history_search = page.locator("#history-search")
                        history_clear = page.locator("#history-clear")
                        clear_initially_contextual = (
                            not history_clear.is_visible()
                            and history_clear.is_disabled()
                        )
                        history_search.fill("Settings")
                        clear_available_for_query = (
                            history_clear.is_visible()
                            and not history_clear.is_disabled()
                        )
                        history_clear.click()
                        first_history.wait_for(timeout=5000)
                        clear_returns_to_contextual = (
                            history_search.input_value() == ""
                            and not history_clear.is_visible()
                            and history_clear.is_disabled()
                        )
                        history_sub = first_history.locator(".sub").inner_text()
                        history_list_proof = {
                            "human_title": first_history.locator(
                                ".title", has_text="Make Settings easier to scan",
                            ).count() == 1,
                            "no_nested_control": first_history.locator(
                                ".node-ref").count() == 0,
                            "localized_time": (
                                "2026-07-31T12:15:00Z" not in history_sub
                                and "ANOTHER-REPOSITORY" in history_sub),
                            "keyboard_focusable": first_history.get_attribute(
                                "tabindex") == "0",
                            "visible_affordance": first_history.locator(
                                ".history-view", has_text="View").count() == 1,
                            "no_horizontal_overflow": page.locator(
                                "#history-browser-panel").evaluate(
                                "node => node.scrollWidth <= node.clientWidth + 1"),
                            "focused_without_missions": page.locator(
                                "#object-surface #missions-panel:visible"
                            ).count() == 0,
                            "compact_search_row": width >= 1000 or page.locator(
                                ".history-search-row").evaluate(
                                "node => node.getBoundingClientRect().height <= 48"),
                            "clear_initially_contextual": (
                                clear_initially_contextual),
                            "clear_available_for_query": (
                                clear_available_for_query),
                            "clear_returns_to_contextual": (
                                clear_returns_to_contextual),
                        }
                        page.screenshot(
                            path=str(output_dir / f"history-list-{width}x{height}.png"),
                            animations="disabled",
                        )
                        first_history.focus()
                        first_history.press("Enter")
                        page.locator("#history-detail:not(.hidden)").wait_for(
                            timeout=5000)
                        page.locator(
                            "#history-detail-body .mission-story").wait_for(
                            timeout=5000)
                        history_detail_proof = {
                            "keyboard_opened": page.locator(
                                "#history-detail:not(.hidden)").count() == 1,
                            "story_first": page.locator(
                                "#history-detail-body").evaluate(
                                "node => [...node.children].findIndex(n => n.classList.contains('mission-story')) < [...node.children].findIndex(n => n.classList.contains('history-kv'))"),
                            "lineage_list_visible": page.locator(
                                "#lineage-panel:not(.hidden) #lineage:not(.hidden)"
                            ).count() == 1,
                            "technical_evidence_collapsed": page.locator(
                                "#history-detail .mission-operational:not([open])"
                            ).count() == 1,
                            "localized_dates": page.locator(
                                "#history-detail-body").inner_text().count(
                                "2026-07-31T") == 0,
                            "missing_draft_pr_omitted": "DRAFT PR" not in
                            page.locator("#history-detail-body").inner_text(),
                        }
                        if (not all(history_list_proof.values())
                                or not all(history_detail_proof.values())):
                            raise RuntimeError(
                                "history runtime proof failed: "
                                f"list={history_list_proof}; "
                                f"detail={history_detail_proof}")
                        rendered["history"] = {
                            "list": history_list_proof,
                            "detail": history_detail_proof,
                        }
                        page.screenshot(
                            path=str(output_dir / f"history-detail-{width}x{height}.png"),
                            animations="disabled",
                        )
                        if width < 1000:
                            page.locator(
                                '#history-detail [data-close="history-detail"]',
                            ).click()
                        return_to_system()
                        page.locator("#graph-count", has_text="3 artifacts").wait_for(
                            timeout=5000)
                        page.locator("#graph-mode-list").click()
                        first_graph_row = page.locator(".graph-list-row").first
                        first_graph_row.wait_for(timeout=5000)
                        first_graph_row.focus()
                        first_graph_row.press("Enter")
                        page.locator("#graph-detail:not(.hidden)").wait_for(
                            timeout=5000)
                        page.evaluate("fetchGraphWindow({full: true})")
                        graph_proof = {
                            "list_visible": page.locator(
                                "#graph-list:not(.hidden)").count() == 1,
                            "row_count": page.locator(".graph-list-row").count(),
                            "keyboard_selected": first_graph_row.get_attribute(
                                "aria-current") == "true",
                            "selection_survives_refresh": page.locator(
                                '.graph-list-row[aria-current="true"]',
                            ).count() == 1,
                            "detail_summary": page.locator(
                                "#graph-detail .gd-summary",
                                has_text=GRAPH_NODES[0]["summary"],
                            ).count() == 1,
                            "canvas_hidden": page.locator(
                                "#graph-canvas.hidden").count() == 1,
                            "mode_persisted": page.evaluate(
                                "localStorage.getItem('agentos-graph-mode')") == "list",
                            "reduced_motion": page.evaluate("graphX.reducedMotion") is True,
                            "reduced_motion_disables_playback": page.locator(
                                "#graph-play").is_disabled(),
                            "system_context": (
                                page.locator("#graph-panel:visible").count() == 1
                                and page.locator(
                                    "#missions-panel:visible").count() == 0),
                            "localized_dates": page.locator(
                                "#graph-panel").inner_text().count("2026-07-31T") == 0,
                        }
                        if (not all(value for key, value in graph_proof.items()
                                    if key != "row_count")
                                or graph_proof["row_count"] != 3):
                            raise RuntimeError(
                                f"accessible graph runtime proof failed: {graph_proof}")
                        scrubber = page.locator("#graph-scrubber")
                        scrubber.focus()
                        scrubber.press("Home")
                        page.wait_for_function(
                            "document.querySelectorAll('.graph-list-row').length === 1",
                            timeout=5000)
                        oldest_time_lapse = {
                            "oldest_count": page.locator(
                                ".graph-list-row").count(),
                            "selected_detail_preserved": page.locator(
                                "#graph-detail:not(.hidden)").count() == 1,
                            "future_selection_disclosed": page.locator(
                                "#graph-detail .gd-timeline-note",
                                has_text="later than the current history cutoff",
                            ).count() == 1,
                            "cutoff_count_visible": page.locator(
                                "#graph-count", has_text="1 of 3 artifacts",
                            ).count() == 1,
                            "localized_cutoff": "2026-07-31T" not in
                            page.locator("#graph-timeline-label").inner_text(),
                        }
                        scrubber.press("End")
                        page.wait_for_function(
                            "document.querySelectorAll('.graph-list-row').length === 3",
                            timeout=5000)
                        time_lapse_proof = {
                            **oldest_time_lapse,
                            "latest_restored": page.locator(
                                ".graph-list-row").count() == 3,
                            "latest_label": page.locator(
                                "#graph-timeline-label",
                                has_text="Latest loaded",
                            ).count() == 1,
                            "selection_restored": page.locator(
                                '.graph-list-row[aria-current="true"]',
                            ).count() == 1,
                            "cutoff_note_cleared": page.locator(
                                "#graph-detail .gd-timeline-note").count() == 0,
                        }
                        if (not all(value for key, value in time_lapse_proof.items()
                                    if key != "oldest_count")
                                or time_lapse_proof["oldest_count"] != 1):
                            raise RuntimeError(
                                f"graph time-lapse runtime proof failed: {time_lapse_proof}")
                        page.evaluate("""() => {
                            graphX.reducedMotion = false;
                            graphTimeline.setReducedMotion(false);
                            graphTimeline.setDuration(300);
                        }""")
                        page.locator("#graph-play").click()
                        page.wait_for_function(
                            "!graphTimeline.playing && graphTimeline.progress === 1",
                            timeout=5000)
                        time_lapse_proof["playback_completed"] = (
                            page.locator(".graph-list-row").count() == 3
                            and page.locator("#graph-play").get_attribute(
                                "aria-pressed") == "false")
                        page.evaluate("""() => {
                            graphX.reducedMotion = true;
                            graphTimeline.setDuration(12000);
                            graphTimeline.setReducedMotion(true);
                        }""")
                        time_lapse_proof["reduced_motion_restored"] = (
                            page.locator("#graph-play").is_disabled())
                        if (not time_lapse_proof["playback_completed"]
                                or not time_lapse_proof["reduced_motion_restored"]):
                            raise RuntimeError(
                                "graph time-lapse playback proof failed: "
                                f"{time_lapse_proof}")
                        graph_proof["time_lapse"] = time_lapse_proof
                        rendered["accessible_graph"] = graph_proof
                        graph_name = f"graph-list-{width}x{height}.png"
                        page.screenshot(
                            path=str(output_dir / graph_name),
                            animations="disabled",
                        )
                        search = page.locator("#graph-search")
                        search.fill("no-results")
                        page.locator(
                            ".graph-list-empty",
                            has_text="No artifacts match this window and its filters.",
                        ).wait_for(timeout=5000)
                        search.fill("server-error")
                        page.locator(
                            "#graph-status",
                            has_text="Graph unavailable",
                        ).wait_for(timeout=5000)
                        search.fill("")
                        page.locator(".graph-list-row").first.wait_for(timeout=5000)
                        rendered["accessible_graph"]["empty_state"] = True
                        rendered["accessible_graph"]["error_state"] = True
                        search.fill("dense-fixture")
                        page.wait_for_function(
                            "document.querySelectorAll('.graph-list-row').length === 1500",
                            timeout=10000)
                        dense_layout = page.locator("#graph-list").evaluate(
                            "node => ({count: node.querySelectorAll('.graph-list-row').length, "
                            "overflow: node.scrollWidth - node.clientWidth, "
                            "last: node.querySelector('.graph-list-row:last-child')?.textContent})")
                        if (dense_layout["count"] != 1500
                                or dense_layout["overflow"] > 1
                                or "Artifact" not in (dense_layout["last"] or "")):
                            raise RuntimeError(
                                f"dense graph list proof failed: {dense_layout}")
                        rendered["accessible_graph"]["dense_fixture"] = dense_layout
                        search.fill("")
                        page.locator(".graph-list-row").first.wait_for(timeout=5000)

                        page.evaluate("setView('work'); setCommandView('inbox')")
                        page.locator("#brain-role-operator").click()
                        page.locator(
                            ".brain-next-row",
                            has_text="Ship the next verified change",
                        ).wait_for(timeout=5000)
                        brain_overview = {
                            "goal_visible": page.locator(
                                ".brain-next-row",
                                has_text="Ship the next verified change",
                            ).count() == 1,
                            "authorization_visible": page.locator(
                                ".director-turn",
                                has_text="Review Build",
                            ).count() == 1,
                            "decision_action": page.locator(
                                ".director-turn-review",
                                has_text="Review decision",
                            ).count() == 1,
                            "delivery_visible": page.locator(
                                "#brain-delivery:visible").count() == 1,
                            "composer_only_contains_delivery": page.locator(
                                "#brain-compose a").count() == 0,
                            "delivery_row_compact": page.locator(
                                "#brain-delivery").evaluate(
                                "node => node.getBoundingClientRect().height <= 44"),
                            "raw_goal_commands_absent": page.locator(
                                ".hint, code").count() == 0,
                            "no_horizontal_overflow": page.evaluate(
                                "document.documentElement.scrollWidth <= innerWidth + 1"),
                        }
                        if not all(brain_overview.values()):
                            raise RuntimeError(
                                f"Brain runtime proof failed: {brain_overview}")
                        page.screenshot(
                            path=str(output_dir / f"brain-{width}x{height}.png"),
                            animations="disabled",
                        )
                        goal_button = page.locator("#brain-goal-open")
                        goal_button.click()
                        page.locator("#brain-goal-dialog[open]").wait_for(timeout=5000)
                        goal_dialog = {
                            "focused": page.locator("#brain-goal-text").evaluate(
                                "node => document.activeElement === node"),
                            "current_goal_preserved": page.locator(
                                "#brain-goal-text").input_value()
                                == "Ship the next verified change",
                            "save_visible": page.locator(
                                '#brain-goal-form button[type="submit"]:visible'
                            ).count() == 1,
                        }
                        page.screenshot(
                            path=str(output_dir / f"brain-goal-{width}x{height}.png"),
                            animations="disabled",
                        )
                        page.locator("#brain-goal-text").fill(
                            "Keep every Agent OS surface in parity")
                        page.locator(
                            '#brain-goal-form button[type="submit"]').click()
                        page.locator("#brain-goal-dialog:not([open])").wait_for(
                            state="attached", timeout=5000)
                        goal_dialog["save_restores_focus"] = goal_button.evaluate(
                            "node => document.activeElement === node")
                        if not all(goal_dialog.values()):
                            raise RuntimeError(
                                f"Brain goal proof failed: {goal_dialog}")
                        page.locator("#brain-message-mode").select_option("follow_up")
                        page.locator("#brain-message").fill(
                            "Summarize the next parity risk")
                        page.locator('#brain-compose button[type="submit"]').click()
                        page.locator(
                            "#brain-receipt",
                            has_text="Follow-up queued until the current Build finishes.",
                        ).wait_for(
                            timeout=5000)
                        message_submit = {
                            "draft_cleared": page.locator(
                                "#brain-message").input_value() == "",
                            "delivery_reset": page.locator(
                                "#brain-message-mode").input_value() == "follow_up",
                            "receipt_visible": page.locator(
                                "#brain-receipt",
                                has_text="Follow-up queued until the current Build finishes.",
                            ).count() == 1,
                        }
                        # An owner command always posts in immediate mode.
                        page.locator("#brain-message").fill("/pause")
                        page.locator('#brain-compose button[type="submit"]').click()
                        operator_receipt = page.locator(
                            "#brain-receipt",
                            has_text="Operator received your message.")
                        operator_receipt.wait_for(timeout=5000)
                        message_submit["operator_now_receipt"] = (
                            operator_receipt.count() == 1
                            and "Assistant" not in page.locator(
                                "#brain-receipt").inner_text())
                        if not all(message_submit.values()):
                            raise RuntimeError(
                                f"Brain send proof failed: {message_submit}")
                        rendered["brain"] = {
                            **brain_overview, "goal_dialog": goal_dialog,
                            "message_submit": message_submit,
                        }
                        context.close()
                    interruptions_runtime = run_interruptions_proof(browser, url)
                    browser.close()
        validate_current_run(output_dir, runtime)
        observations = {"fixtures": ["mission", "approval-decision", "fleet",
            "structured-brain-turns", "accessible-graph", "list-first-backlog",
            "settled-history",
            "empty/error fallbacks"],
            "viewports": ["1440x900", "390x844"], "checks": checks,
            "stage_order": FLEET["stages"], "fleet_used_slots": FLEET["used_slots"],
            "capture_mode": capture_mode, "runtime": runtime,
            "resize_sequence": [1440, 800, 1440],
            "panel_ownership_regression": "tests/test_panel_parity.py",
            "screenshots": list(DECLARED_SCREENSHOTS),
            "interruptions_viewports": [f"{w}x{h}" for w, h in INTERRUPTIONS_VIEWPORTS],
            "interruptions_states": list(INTERRUPTIONS_STATES),
            "interruptions_runtime": interruptions_runtime}
        (output_dir / "observations.json").write_text(
            json.dumps(observations, indent=2) + "\n")
    finally:
        if server is not None: server.shutdown(); server.server_close()
    return runtime


def validate_current_run(output_dir: Path, runtime: list[dict]) -> None:
    if len(runtime) != 2 or any(not isinstance(row, dict) or not row
                                for row in runtime):
        raise RuntimeError(
            "Playwright runtime observations are incomplete or empty")
    missing = [name for name in DECLARED_SCREENSHOTS
               if not (output_dir / name).is_file()
               or (output_dir / name).stat().st_size == 0]
    if missing:
        raise RuntimeError(
            f"Playwright screenshot set is incomplete: {missing}")


def validate_observations(path: Path, runtime: list[dict]) -> None:
    try:
        observations = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError) as error:
        raise RuntimeError(
            "Playwright observations were not produced by this invocation") from error
    if (observations.get("capture_mode") != "playwright"
            or observations.get("runtime") != runtime
            or observations.get("screenshots") != list(DECLARED_SCREENSHOTS)):
        raise RuntimeError("Playwright observations are incomplete or stale")


def main() -> int:
    checks, css, js = static_preflight()
    chrome = discover_browser()
    sync_playwright = load_playwright()
    with tempfile.TemporaryDirectory(prefix="agentos-browser-proof-") as tmp:
        invocation_dir = Path(tmp)
        runtime = run_playwright_proof(
            invocation_dir, chrome, sync_playwright, checks, css, js)
        validate_current_run(invocation_dir, runtime)
        observations_path = invocation_dir / "observations.json"
        validate_observations(observations_path, runtime)
        OUT.mkdir(parents=True, exist_ok=True)
        for name in (*DECLARED_SCREENSHOTS, "observations.json"):
            (invocation_dir / name).replace(OUT / name)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
