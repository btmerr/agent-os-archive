#!/usr/bin/env python3
"""Operator browser proof for the bounded mission collection cockpit.

This serves the *real* production web assets (`agentos/web/index.html`,
`style.css`, `app.js`, fonts, icons) behind a small inline fixture API, then
drives the compact Inbox/Missions reader through its four states —

  * loaded            — a healthy, bounded page of missions
  * truncated         — a windowed page with a working "Load older" control
  * stale             — rows that survived a later refresh failure
  * cold              — a first-load failure with a named, retryable error

— at both desktop (1440x900) and phone (390x844) sizes, writing one screenshot
per (state, size) into an operator-selected directory.

It is an *operator* proof, not a unit test: nothing here is imported by the
test suite, the fixtures are inline (there is no fixture tree), and screenshots
are written ONLY to a directory outside this repository. Point `--out` at a
scratch directory, or omit it to get a fresh system temp directory; a path
inside the repository is refused so proof artifacts can never be committed.

Usage:
    python3 tools/verify_mission_collection_browser.py [--out DIR] [--keep-open]

Requires Playwright (`pip install playwright && playwright install chromium`).
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

REPO_ROOT = Path(__file__).resolve().parents[1]
WEB_ROOT = REPO_ROOT / "agentos" / "web"

VIEWPORTS = [("desktop", 1440, 900), ("phone", 390, 844)]
STATES = ["loaded", "truncated", "stale", "cold", "merged", "superseded"]

CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".woff2": "font/woff2",
    ".png": "image/png",
    ".webmanifest": "application/manifest+json",
}


# ---- inline bounded fixtures ------------------------------------------------

def _mission(mid, *, state="SPEC_READY", goal=None, queued=False, merged=False,
             displayed_state=None, superseded_by=None, blocked=None,
             engine="codex", position=None, events=7, updated=None):
    """One summary row shaped exactly like the service page projection."""
    admission = {
        "status": "queued" if queued else "immediate",
        "kind": "repository_queue" if queued else "immediate",
        "provisional": False,
        "position": position, "entered_at": None, "wait_age_seconds": 42,
        "reason": "repository queue behind M-ahead" if queued else None,
        "holder_ref": ({"id": "M-ahead", "type": "Mission", "label": "ahead of you"}
                       if queued else None),
    }
    return {
        "mission_id": mid,
        "mission_ref": {"id": mid, "type": "Mission", "label": goal or mid},
        "state": state, "displayed_state": displayed_state or state,
        "superseded_by": superseded_by, "merged": merged,
        "blocked_reason": blocked,
        "goal": goal or f"mission {mid}",
        "repository": {"root": f"/repos/{mid}", "slug": f"acme/{mid}"},
        "engine": engine, "execution_role": {"role": "implementer"},
        "admission": admission, "event_count": events,
        "updated_at": updated or f"2026-07-20T00:00:00.{mid[-6:].rjust(6, '0')}Z",
    }


def _integrity(healthy=True):
    return {
        "chain_healthy": healthy, "checked_count": 1280,
        "grandfathered_count": 0, "first_break": None,
        "evidence_claim": {"level": "locally-integrity-checked",
                           "chain_healthy": healthy},
    }


def _page(rows, *, total, next_cursor=None):
    returned = len(rows)
    return {
        "missions": rows,
        "integrity": _integrity(),
        "pagination": {
            "limit": 50, "returned": returned, "total": total,
            "has_more": next_cursor is not None, "next_cursor": next_cursor,
            "truncated": returned < total,
        },
    }


LOADED_PAGE = _page([
    _mission("M000001", state="RUNNING", goal="Bounded collection projection"),
    _mission("M000002", state="SPEC_READY", goal="Cursor traversal tests"),
    _mission("M000003", state="AWAITING_APPROVAL", goal="Truncation banner",
             blocked="waiting on operator approval"),
    _mission("M000004", state="APPROVED", goal="Queued behind repo lease",
             queued=True, position=2),
], total=4)

SETTLED = {
    "merged": _mission(
        "M-MERGED", state="DRAFT_READY", displayed_state="MERGED", merged=True,
        goal="Observed foreign pull request merge"),
    "superseded": _mission(
        "M-SUPERSEDED", state="CANCELLED", displayed_state="SUPERSEDED",
        superseded_by="https://github.com/acme/successor/pull/42",
        goal="Delivered work replaced by successor"),
}


def _detail(summary):
    return {
        **summary,
        "mission": {"goal": summary["goal"], "outcome": "settled truth recorded",
                    "repository": {"root": summary["repository"]["root"],
                                   "slug": summary["repository"]["slug"],
                                   "base_branch": "main", "base_commit": "a" * 40},
                    "engine": "codex"},
        "events": [{"kind": "workflow.transition", "at": "2026-07-21T00:00:00Z"}],
        "mission_digest": "sha256:" + "b" * 64,
        "pull_request_url": "https://github.com/acme/work/pull/7",
        "evidence": {"passed": True, "commands": 1},
        "review": None, "usage": {}, "related_missions": [],
    }


DETAILS = {row["mission_id"]: _detail(row) for row in SETTLED.values()}

TRUNCATED_HEAD = _page(
    [_mission(f"M{100000 + i:06d}", goal=f"windowed mission {i}")
     for i in range(50)],
    total=250, next_cursor="CURSOR-OLDER-1")
# The older page advances the window (rows 51–100 of 250) but the collection is
# still larger than what has been served, so it keeps a live cursor and
# `has_more`. That leaves the proof internally consistent — "100 of 250" with a
# working "Load older" control — instead of claiming 150 unreachable rows.
TRUNCATED_OLDER = _page(
    [_mission(f"M{100050 + i:06d}", goal=f"older mission {i}")
     for i in range(50)],
    total=250, next_cursor="CURSOR-OLDER-2")

FLEET_FIXTURE = {
    "engines": [{"engine": "codex", "health": "available", "used_slots": 1,
                 "available_slots": 1, "capacity": 2}],
    "running_missions": [{"engine": "codex", "goal": "Bounded collection projection",
                          "mission_id": "M000001", "state": "RUNNING", "stage": "RUN"}],
    "used_slots": 1, "available_slots": 1,
    "stages": ["RUN", "VERIFY", "REVIEW", "DELIVER"],
    "autonomy": "active", "burn": {}, "doctor": {"findings": []},
}

# Empty-but-valid stubs for every other endpoint the refresh cycle touches, so
# only the missions reader is under test.
EMPTY_STUBS = {
    "/api/v1/jobs": [], "/api/v1/backlog": [], "/api/v1/conversations": [],
    "/api/v1/decisions": [], "/api/v1/activity": [], "/api/v1/repos": [],
    "/api/v1/cockpit/fleet": FLEET_FIXTURE,
}


class ProofState:
    """The mode the fixture server answers `/api/v1/missions` in.

    `stale` serves one good page then fails, so a background refresh turns the
    loaded rows stale; `cold` fails from the first request.
    """

    def __init__(self):
        self.mode = "loaded"
        self.mission_requests = 0

    def reset(self, mode):
        self.mode = mode
        self.mission_requests = 0


def _make_handler(state: ProofState):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):  # quiet
            pass

        def _send(self, body: bytes, content_type: str, status: int = 200):
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Set-Cookie", "agentos_csrf=proof; Path=/")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, value, status: int = 200):
            self._send(json.dumps(value).encode(), "application/json", status)

        def _fail_missions(self):
            self._json({"error": "collection_unavailable",
                        "detail": "fixture: mission collection is down"}, 503)

        def do_GET(self):
            parsed = urlsplit(self.path)
            route = parsed.path
            if route == "/api/v1/missions":
                state.mission_requests += 1
                if state.mode == "cold":
                    return self._fail_missions()
                if state.mode == "stale" and state.mission_requests > 1:
                    return self._fail_missions()
                if state.mode == "truncated":
                    if "cursor=" in parsed.query:
                        return self._json(TRUNCATED_OLDER)
                    return self._json(TRUNCATED_HEAD)
                if state.mode in SETTLED:
                    return self._json(_page([SETTLED[state.mode]], total=1))
                return self._json(LOADED_PAGE)
            if route.startswith("/api/v1/missions/"):
                mission_id = route.rsplit("/", 1)[-1]
                return self._json(DETAILS.get(mission_id, {}),
                                  200 if mission_id in DETAILS else 404)
            if route == "/api/v1/history":
                rows = list(SETTLED.values()) if state.mode in SETTLED else []
                return self._json({"query": "", "match_count": len(rows),
                                   "limit": 50, "capped": False,
                                   "results": rows})
            if route in EMPTY_STUBS:
                return self._json(EMPTY_STUBS[route])
            if route.startswith("/api/"):
                return self._json([])
            return self._serve_asset(route)

        def _serve_asset(self, route):
            name = "index.html" if route in ("/", "/index.html") else route.lstrip("/")
            path = (WEB_ROOT / name).resolve()
            if WEB_ROOT.resolve() not in path.parents or not path.is_file():
                return self._send(b"not found", "text/plain", 404)
            content_type = CONTENT_TYPES.get(path.suffix, "application/octet-stream")
            self._send(path.read_bytes(), content_type)

    return Handler


def _resolve_out_dir(raw: str | None) -> Path:
    if raw is None:
        out = Path(tempfile.mkdtemp(prefix="mission-collection-proof-"))
        return out
    out = Path(raw).expanduser().resolve()
    repo = REPO_ROOT.resolve()
    if out == repo or repo in out.parents:
        raise SystemExit(
            f"refusing to write proof artifacts inside the repository ({out}); "
            "choose a scratch directory outside the git worktree")
    out.mkdir(parents=True, exist_ok=True)
    return out


def run(out_dir: Path, *, keep_open: bool) -> int:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("Playwright is required: pip install playwright && "
              "playwright install chromium", file=sys.stderr)
        return 2

    if not (WEB_ROOT / "app.js").is_file():
        print(f"production web assets not found under {WEB_ROOT}", file=sys.stderr)
        return 2

    state = ProofState()
    server = ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(state))
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{port}"
    written = []
    observations = []
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            for state_name in STATES:
                for label, width, height in VIEWPORTS:
                    state.reset(state_name)
                    context = browser.new_context(
                        viewport={"width": width, "height": height})
                    page = context.new_page()
                    page.goto(base + "/", wait_until="networkidle")
                    # Surface the compact Missions view on the phone so the
                    # relocated missions panel is on screen.
                    if width < 1000:
                        try:
                            page.click('[data-command-view="missions"]', timeout=2000)
                        except Exception:
                            pass
                    if state_name == "truncated":
                        try:
                            page.click("button.load-older", timeout=4000)
                            page.wait_for_timeout(600)
                        except Exception:
                            pass
                    if state_name == "stale":
                        # Wait past a refresh tick so the now-failing API turns
                        # the loaded rows stale.
                        page.wait_for_timeout(5000)
                    expected = None
                    if state_name in SETTLED:
                        fixture = SETTLED[state_name]
                        expected = fixture["displayed_state"]
                        page.evaluate("missionId => selectMission(missionId)",
                                      fixture["mission_id"])
                        page.wait_for_timeout(400)
                        # A production refresh must update data without
                        # clearing the operator's selected mission/detail.
                        page.evaluate("refresh()")
                        page.wait_for_timeout(700)
                        selected = page.evaluate("selectedMission")
                        detail_text = page.locator("#workbench").inner_text()
                        passed = (selected == fixture["mission_id"]
                                  and expected in detail_text)
                        observations.append({
                            "state": state_name, "viewport": label,
                            "width": width, "height": height,
                            "expected_displayed_state": expected,
                            "selection_preserved": selected == fixture["mission_id"],
                            "detail_visible": expected in detail_text,
                            "passed": passed,
                        })
                    page.wait_for_timeout(600)
                    shot = out_dir / f"{state_name}-{label}-{width}x{height}.png"
                    page.screenshot(path=str(shot), full_page=True)
                    written.append(shot)
                    context.close()
            if keep_open:
                input("Press Enter to close the browser…")
            browser.close()
    finally:
        server.shutdown()

    observation_path = out_dir / "observations.json"
    observation_path.write_text(json.dumps({
        "production_assets": str(WEB_ROOT),
        "viewports": [{"name": n, "width": w, "height": h}
                      for n, w, h in VIEWPORTS],
        "observations": observations,
        "passed": bool(observations) and all(item["passed"] for item in observations),
    }, indent=2) + "\n", encoding="utf-8")

    print(f"wrote {len(written)} screenshots to {out_dir}")
    for shot in written:
        print(f"  {shot.name}")
    print(f"  {observation_path.name}")
    return 0 if all(item["passed"] for item in observations) else 1


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--out", default=None,
        help="output directory for screenshots (must be OUTSIDE the repo; "
             "a fresh system temp dir is created if omitted)")
    parser.add_argument(
        "--keep-open", action="store_true",
        help="pause with the browser open after the last screenshot")
    args = parser.parse_args(argv)
    out_dir = _resolve_out_dir(args.out)
    return run(out_dir, keep_open=args.keep_open)


if __name__ == "__main__":
    raise SystemExit(main())
