#!/usr/bin/env python3
"""Assertion-driven browser proof for the production cockpit refresh client.

Artifacts are written only to the operator-selected --output directory.
Requires the Playwright Python package and an installed Chromium browser.
"""

from __future__ import annotations

import argparse
import json
import mimetypes
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit


ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / "agentos" / "web"


class Fixture:
    def __init__(self):
        self.lock = threading.Lock()
        self.calls = []
        self.snapshot_active = 0
        self.snapshot_max = 0
        self.changes_active = 0
        self.changes_max = 0
        self.diagnostic_active = {"doctor": 0, "scoreboard": 0}
        self.diagnostic_max = {"doctor": 0, "scoreboard": 0}
        self.revision = 0
        self.fail_activity = False
        self.invalidate = threading.Event()
        self.answers = []

    def record(self, resource, entering=True):
        with self.lock:
            self.calls.append({
                "resource": resource, "at": time.time(),
                "entering": entering,
            })
            if resource == "snapshot":
                self.snapshot_active += 1 if entering else -1
                self.snapshot_max = max(
                    self.snapshot_max, self.snapshot_active)
            elif resource == "changes":
                self.changes_active += 1 if entering else -1
                self.changes_max = max(
                    self.changes_max, self.changes_active)
            elif resource in self.diagnostic_active:
                self.diagnostic_active[resource] += 1 if entering else -1
                self.diagnostic_max[resource] = max(
                    self.diagnostic_max[resource],
                    self.diagnostic_active[resource],
                )

    def snapshot(self):
        self.revision += 1
        now = "2026-07-28T12:00:%02dZ" % (self.revision % 60)
        mission = {
            "mission_id": "01KPROOFMISSION000000000001", "state": "RUNNING",
            "displayed_state": "RUNNING", "goal": "Prove cockpit transport",
            "repository": {"root": "/fixture", "slug": "fixture"},
            "engine": "codex", "event_count": self.revision,
            "updated_at": now, "admission": {"status": "immediate"},
        }
        values = {
            "director": {
                "status": {"enabled": False},
                "thread": {"enabled": False, "entries": []},
            },
            "jobs": [],
            "backlog": [],
            "conversations": [{
                "conversation_id": "01KPROOFCONVERSATION000001",
                "idea": "Plan the bounded refresh",
                "last_oracle": f"Ready at revision {self.revision}.",
                "engine": "codex", "updated_at": now,
            }],
            "decisions": [{
                "decision_id": "01KPROOFDECISION00000000001",
                "kind": "fix_exhausted_disposition",
                "title": "Choose recovery", "why_now": "The fix budget ended.",
                "options": [], "option_effects": {},
                "default": "continue", "consequence_if_ignored": "Work waits.",
                "mission_id": mission["mission_id"],
                "mission_goal": mission["goal"], "pr_number": None,
                "pr_url": None, "created_at": now,
                "recovery_hint": {
                    "recommended_action": "continue",
                    "reason": "Continue with the recorded recovery.",
                },
            }],
            "missions": {
                "missions": [mission],
                "pagination": {"total": 1, "has_more": False,
                               "next_cursor": None},
            },
            "activity": [{
                "node_id": f"activity-{self.revision}", "type": "Event",
                "creator": "proof", "summary": f"revision {self.revision}",
                "created_at": now,
            }],
            "fleet": {
                "engines": [{"engine": "codex", "health": "available",
                             "used_slots": 1, "available_slots": 1,
                             "capacity": 2}],
                "running_missions": [{
                    "mission_id": mission["mission_id"],
                    "goal": mission["goal"], "engine": "codex",
                    "state": "RUNNING", "stage": "RUN",
                }],
                "used_slots": 1, "available_slots": 1,
                "stages": ["RUN", "VERIFY", "REVIEW", "DELIVER"],
                "autonomy": "active", "github_quota": {},
                "doctor": {"findings": []},
            },
        }
        resources = {}
        for name, value in values.items():
            failed = name == "activity" and self.fail_activity
            resources[name] = {
                "value": value, "observed_at": now, "available": True,
                "stale": failed,
                "error": ({"code": "fixture.failure",
                           "detail": "fixture activity failure"}
                          if failed else None),
                "bounds": {"cap": 50, "truncated": False},
            }
        return {"cursor": f"proof-{self.revision}",
                "observed_at": now, "resources": resources}


def handler_type(fixture):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *_args):
            pass

        def send_bytes(self, body, content_type, status=200):
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def send_json(self, value):
            self.send_bytes(
                json.dumps(value, separators=(",", ":")).encode(),
                "application/json",
            )

        def do_GET(self):
            path = urlsplit(self.path).path
            if path == "/api/v1/cockpit/snapshot":
                fixture.record("snapshot")
                time.sleep(0.7)
                try:
                    self.send_json(fixture.snapshot())
                finally:
                    fixture.record("snapshot", False)
                return
            if path == "/api/v1/cockpit/changes":
                fixture.record("changes")
                try:
                    signaled = fixture.invalidate.wait(1.5)
                    fixture.invalidate.clear()
                    self.send_json({
                        "cursor": f"change-{fixture.revision}",
                        "invalidated": ([{"resource": "activity",
                                          "observed_at": time.time()}]
                                        if signaled else []),
                        "timed_out": not signaled,
                    })
                finally:
                    fixture.record("changes", False)
                return
            if path == "/api/v1/decisions/01KPROOFDECISION00000000001":
                self.send_json({
                    "decision_id": "01KPROOFDECISION00000000001",
                    "diagnostic": "HEAVY DETAIL MARKER: verification failed",
                    "changed_files": ["agentos/server.py"],
                    "original_limits": {"max_diff_lines": 1200},
                    "proposed_limits": {"max_diff_lines": 1431},
                    "options": ["continue"],
                    "option_effects": {"continue": "Resume the repair."},
                })
                return
            if path in ("/api/v1/doctor", "/api/v1/scoreboard"):
                name = path.rsplit("/", 1)[-1]
                fixture.record(name)
                time.sleep(0.7)
                try:
                    self.send_json(
                        {"usage": {"engines": {}}, "hosts": {"configured": False}}
                        if name == "doctor"
                        else {"engines": {}, "shadow_review": None})
                finally:
                    fixture.record(name, False)
                return
            if path.startswith("/api/v1/missions/"):
                self.send_json({
                    "mission_id": path.rsplit("/", 1)[-1],
                    "state": "RUNNING", "goal": "Prove cockpit transport",
                    "events": [], "evidence": {}, "repository": {
                        "root": "/fixture", "slug": "fixture"},
                })
                return
            if path.startswith("/api/v1/conversations/"):
                self.send_json({
                    "conversation_id": path.rsplit("/", 1)[-1],
                    "payload": {"turns": [
                        {"role": "user", "text": "Plan it"},
                        {"role": "oracle", "text": "Ready."},
                    ]},
                })
                return
            name = "index.html" if path in ("/", "/operator") else path[1:]
            candidate = (WEB / name).resolve()
            if WEB.resolve() not in candidate.parents or not candidate.is_file():
                self.send_json({"error": "not_found"})
                return
            content_type = mimetypes.guess_type(candidate.name)[0]
            self.send_bytes(
                candidate.read_bytes(),
                content_type or "application/octet-stream",
            )

        def do_POST(self):
            path = urlsplit(self.path).path
            if path == (
                    "/api/v1/decisions/01KPROOFDECISION00000000001/answer"):
                length = int(self.headers.get("Content-Length", "0"))
                fixture.answers.append(json.loads(self.rfile.read(length)))
                self.send_json({"status": "recorded"})
                return
            self.send_bytes(b'{"error":"not_found"}', "application/json", 404)

    return Handler


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    output = args.output.expanduser().resolve()
    if output == ROOT or ROOT in output.parents:
        raise SystemExit("--output must be outside the repository")
    output.mkdir(parents=True, exist_ok=True)

    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise SystemExit("Playwright is required for browser proof") from exc

    fixture = Fixture()
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler_type(fixture))
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    observations = {}
    failures = []
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            for label, viewport in (
                ("desktop", {"width": 1440, "height": 900}),
                ("phone", {"width": 390, "height": 844}),
            ):
                page = browser.new_page(viewport=viewport)
                page.goto(base, wait_until="domcontentloaded")
                page.wait_for_selector("#missions .card", timeout=10_000)
                page.locator("#missions .card").first.click()
                page.locator("#planning .card").first.click()
                mission_title = page.locator("#wb-title").text_content()
                conversation_text = page.locator("#conversation").text_content()
                decision = page.locator(
                    '[data-decision-id="01KPROOFDECISION00000000001"]')
                if "HEAVY DETAIL MARKER" in decision.text_content():
                    failures.append(f"{label}: heavy detail rendered eagerly")
                decision.locator(".decision-detail summary").click()
                page.wait_for_selector(
                    '.decision-detail-body:has-text("HEAVY DETAIL MARKER")')
                if "agentos/server.py" not in decision.text_content():
                    failures.append(f"{label}: expanded heavy detail missing")
                answer_count = len(fixture.answers)
                decision.locator(".actions button", has_text="continue").click()
                page.wait_for_timeout(1700)
                if len(fixture.answers) != answer_count + 1:
                    failures.append(f"{label}: compact recovery action failed")
                fixture.fail_activity = True
                before = len([
                    c for c in fixture.calls
                    if c["resource"] == "snapshot" and c["entering"]])
                page.evaluate("refresh(); refresh(); refresh()")
                page.wait_for_timeout(1700)
                after = len([
                    c for c in fixture.calls
                    if c["resource"] == "snapshot" and c["entering"]])
                if after - before != 2:
                    failures.append(
                        f"{label}: invalidations did not coalesce to one follow-up")
                if not page.locator(
                        "#activity-panel .snapshot-resource-state").count():
                    failures.append(f"{label}: stale resource state not visible")
                if f"revision {fixture.revision}" not in page.locator(
                        "#planning").text_content():
                    failures.append(
                        f"{label}: sibling conversation did not update")
                if not page.locator(
                        '[data-decision-id="01KPROOFDECISION00000000001"]'
                        ).count():
                    failures.append(f"{label}: answer action was not preserved")
                if not mission_title or not conversation_text:
                    failures.append(f"{label}: selected details did not load")
                if page.locator("#wb-title").text_content() != mission_title:
                    failures.append(f"{label}: mission selection was cleared")
                visible_before = len(fixture.calls)
                hidden_diagnostics_before = {
                    name: len([c for c in fixture.calls
                               if c["resource"] == name and c["entering"]])
                    for name in ("doctor", "scoreboard")
                }
                page.evaluate("""
                    Object.defineProperty(document, "hidden",
                      {configurable: true, value: true});
                    document.dispatchEvent(new Event("visibilitychange"));
                    setView("system");
                """)
                page.wait_for_timeout(1700)
                hidden_calls = fixture.calls[visible_before:]
                if any(call["entering"] and call["resource"] in
                       ("snapshot", "changes", "doctor", "scoreboard")
                       for call in hidden_calls):
                    failures.append(f"{label}: hidden page issued refresh work")
                for name, before_count in hidden_diagnostics_before.items():
                    count = len([c for c in fixture.calls
                                 if c["resource"] == name and c["entering"]])
                    if count != before_count:
                        failures.append(
                            f"{label}: hidden page fetched {name}")
                resume_before = {
                    name: len([c for c in fixture.calls
                               if c["resource"] == name and c["entering"]])
                    for name in ("snapshot", "changes")
                }
                page.evaluate("""
                    Object.defineProperty(document, "hidden",
                      {configurable: true, value: false});
                    document.dispatchEvent(new Event("visibilitychange"));
                """)
                page.wait_for_timeout(900)
                for name in ("snapshot", "changes"):
                    count = len([c for c in fixture.calls
                                 if c["resource"] == name and c["entering"]])
                    if count != resume_before[name] + 1:
                        failures.append(
                            f"{label}: visibility restore did not issue one {name}")
                diagnostics_before = {
                    name: len([c for c in fixture.calls
                               if c["resource"] == name and c["entering"]])
                    for name in ("doctor", "scoreboard")
                }
                page.evaluate("setView('system'); setView('system')")
                page.wait_for_timeout(1000)
                for name, before_count in diagnostics_before.items():
                    count = len([c for c in fixture.calls
                                 if c["resource"] == name and c["entering"]])
                    if count != before_count + 1:
                        failures.append(
                            f"{label}: diagnostics guard did not coalesce {name}")
                page.screenshot(path=str(output / f"{label}.png"),
                                full_page=True)
                observations[label] = {
                    "mission_detail": mission_title,
                    "conversation_detail": conversation_text,
                    "manifest": page.locator(
                        'link[rel="manifest"]').get_attribute("href"),
                }
                page.close()
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    observations["transport"] = {
        "snapshot_max_concurrency": fixture.snapshot_max,
        "changes_max_concurrency": fixture.changes_max,
        "diagnostic_max_concurrency": fixture.diagnostic_max,
        "calls": fixture.calls,
    }
    if fixture.snapshot_max != 1:
        failures.append("snapshot request concurrency exceeded one")
    if fixture.changes_max != 1:
        failures.append("visible-page long-poll concurrency was not one")
    if any(value > 1 for value in fixture.diagnostic_max.values()):
        failures.append("System diagnostic requests overlapped")
    observations["failures"] = failures
    (output / "observations.json").write_text(
        json.dumps(observations, indent=2, sort_keys=True) + "\n")
    if failures:
        raise SystemExit("\n".join(failures))


if __name__ == "__main__":
    main()
