#!/usr/bin/env python3
"""Browser proof for the Visual Time Machine Canvas vertical slice.

The harness serves the production Work assets, proves the explicitly labelled
fixture prototype at desktop and compact widths, then proves the same component
against the live API shape including Known Good and restore-as-new-Build calls.
"""

from __future__ import annotations

import argparse
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit


ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / "agentos" / "web"
DEFAULT_OUT = (
    ROOT / "docs" / "design" / "visual-time-machine-agent-blame"
    / "runtime-proof"
)
CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".woff2": "font/woff2",
    ".png": "image/png",
    ".webmanifest": "application/manifest+json",
}


def svg_preview(title: str, accent: str, variant: int) -> str:
    cards = (
        '<rect x="38" y="82" width="178" height="146" rx="12" fill="#fff"/>'
        '<rect x="230" y="82" width="178" height="146" rx="12" fill="#fff"/>'
        '<rect x="422" y="82" width="178" height="146" rx="12" fill="#fff"/>'
        if variant else
        '<rect x="38" y="82" width="356" height="146" rx="12" fill="#fff"/>'
        '<rect x="408" y="82" width="192" height="146" rx="12" fill="#fff"/>'
    )
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" width="640" height="320" '
        'viewBox="0 0 640 320"><rect width="640" height="320" rx="18" '
        'fill="#edf0f4"/><rect x="18" y="18" width="604" height="284" '
        'rx="15" fill="#faf9f7"/><circle cx="44" cy="44" r="6" '
        f'fill="{accent}"/><rect x="60" y="37" width="160" height="14" '
        'rx="7" fill="#24252a"/><rect x="38" y="62" width="236" '
        f'height="8" rx="4" fill="#a9abb2"/>{cards}<rect x="54" y="102" '
        f'width="126" height="10" rx="5" fill="{accent}"/><rect x="54" '
        'y="127" width="126" height="8" rx="4" fill="#c8cad0"/>'
        '<rect x="54" y="146" width="92" height="8" rx="4" '
        f'fill="#d9dbe0"/><text x="320" y="278" text-anchor="middle" '
        f'font-family="system-ui" font-size="13" fill="#666b73">{title}</text></svg>'
    )
    from urllib.parse import quote
    return "data:image/svg+xml;charset=utf-8," + quote(svg)


WORK_ID = "idea-I-VISUAL-HISTORY"
WORK = {
    "work_id": WORK_ID,
    "title": "Build a calmer visual editor",
    "repository": {"root": "/repos/agent-os-v1", "slug": "btmerr/agent-os-v1"},
    "status": "note", "status_label": "Note",
    "updated_at": "2026-07-31T14:20:00Z",
    "revision": {
        "id": "I-VISUAL-HISTORY", "digest": "sha256:work-revision",
        "number": 7, "created_at": "2026-07-31T14:20:00Z",
    },
    "content": {
        "format": "note",
        "sections": [
            {"heading": "Product direction", "body": "Make visual work reversible and explainable."},
            {"heading": "Protected qualities", "body": "Keep hierarchy, touch behavior, and calm density."},
            {"heading": "Current question", "body": "Which direction should become the new baseline?"},
        ],
        "canvas": {"view": "canvas", "items": [
            {"id": "section-0", "x": 26, "y": 32},
            {"id": "section-1", "x": 366, "y": 66},
            {"id": "section-2", "x": 706, "y": 38},
        ]},
        "constraints": [], "accepted_suggestions": [],
    },
    "suggestions": [], "accepted_suggestions": [], "undo_available": False,
}


def live_page() -> dict:
    rows = []
    for index, (title, accent, status, basis) in enumerate((
        ("First complete flow", "#7566b3", "intermediate", "associated"),
        ("Mobile review passed", "#3a2d7c", "known_good", "exact"),
        ("Responsive cleanup", "#4d7c59", "intermediate", "associated"),
        ("Current direction", "#9a5368", "current", "exact"),
    ), start=12):
        version_id = f"01K-VISUAL-{index}"
        rows.append({
            "id": version_id, "digest": f"sha256:visual-{index}",
            "number": index, "label": f"Version {index}", "status": status,
            "is_current": status == "current",
            "is_known_good": status == "known_good", "was_restored": False,
            "title": title, "summary": "Captured after a complete visual review.",
            "created_at": f"2026-07-31T14:{index}:00Z",
            "preview": {"digest": f"sha256:visual-{index}",
                        "mime_type": "image/svg+xml", "bytes": 1,
                        "url": svg_preview(f"Version {index}", accent, index % 2)},
            "source": {"repository_root": "/repos/agent-os-v1",
                       "commit": str(index % 9 + 1) * 40,
                       "paths": ["agentos/web/work.js", "agentos/web/work.css"]},
            "view": {"route": "/work", "viewport": {"width": 1440, "height": 900},
                     "zoom": 1, "pan": {"x": 0, "y": 0}},
            "runtime": {"replay_commands": [["python3", "-m", "agentos", "serve"]],
                        "verification_commands": [["python3", "tools/test_gate.py"]]},
            "replay": {"key": "runtime_replayable", "rank": 3,
                       "label": "Runtime-replayable",
                       "reason": "Recorded source and runtime commands can relaunch this view."},
            "attribution": {"basis": basis,
                "summary": "Recorded prompt, execution, review, and source identities explain this change.",
                "steps": [
                    {"kind": "request", "label": "Owner direction",
                     "detail": "Protect the visual hierarchy and make recovery reversible."},
                    {"kind": "execution", "label": "Codex change",
                     "detail": "Recomposed the responsive Canvas and saved the result."},
                    {"kind": "review", "label": "Independent review",
                     "detail": "Checked wide, compact, keyboard, and touch behavior."},
                ]},
            "restore": None,
            "actions": {"compare": True, "mark_known_good": status != "known_good",
                        "restore": True, "why": True},
        })
    return {"contract_version": 1, "mode": "live",
            "work": {"id": WORK_ID, "title": WORK["title"],
                     "repository": WORK["repository"]},
            "versions": rows, "selected_version_id": rows[1]["id"],
            "known_good_version_id": rows[1]["id"],
            "pagination": {"limit": 200, "returned": len(rows),
                           "total": len(rows), "has_more": False}}


class Handler(BaseHTTPRequestHandler):
    page = live_page()
    calls = []

    def log_message(self, _format, *_args):
        pass

    def _json(self, value, status=200):
        body = json.dumps(value).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _asset(self, route):
        name = "work.html" if route in ("/work", "/work-preview") else route.lstrip("/")
        path = (WEB / name).resolve()
        if WEB.resolve() not in path.parents or not path.is_file():
            return self._json({"error": "not_found"}, 404)
        body = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", CONTENT_TYPES.get(path.suffix, "application/octet-stream"))
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if name == "work.html":
            self.send_header("Set-Cookie", "agentos_csrf=proof; Path=/; SameSite=Strict")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        route = urlsplit(self.path).path
        if route == f"/api/v1/work/{WORK_ID}/visual-versions":
            return self._json(type(self).page)
        if route == f"/api/v1/work/{WORK_ID}":
            return self._json(WORK)
        if route == "/api/v1/work":
            return self._json({"work": [WORK], "pagination": {
                "limit": 50, "returned": 1, "total": 1, "has_more": False}})
        return self._asset(route)

    def do_POST(self):
        route = urlsplit(self.path).path
        if ("agentos_csrf=proof" not in self.headers.get("Cookie", "")
                or self.headers.get("X-Agentos-Csrf") != "proof"):
            return self._json({"error": "csrf_required"}, 403)
        length = int(self.headers.get("Content-Length") or 0)
        request = json.loads(self.rfile.read(length) or b"{}")
        type(self).calls.append({"route": route, "body": request})
        if route.endswith("/known-good"):
            version_id = route.split("/")[-2]
            for version in type(self).page["versions"]:
                version["is_known_good"] = version["id"] == version_id
            type(self).page["known_good_version_id"] = version_id
            return self._json(type(self).page, 201)
        if route.endswith("/restore"):
            return self._json({
                "status": "build_created", "contract_version": 1,
                "version_id": route.split("/")[-2], "receipt_id": "R-RESTORE",
                "idempotent": False,
                "build": {"id": "M-RESTORE-1", "build_id": "build-M-RESTORE-1",
                          "title": "Restore Mobile review passed", "state": "Needs you",
                          "state_detail": "Your direction is needed before this Build can continue."},
                "next_action": "Review the new Build specification before it runs.",
            }, 201)
        return self._json({"error": "not_found"}, 404)


def check_no_horizontal_overflow(page):
    dimensions = page.evaluate("""() => ({
      scroll: document.documentElement.scrollWidth,
      client: document.documentElement.clientWidth
    })""")
    if dimensions["scroll"] > dimensions["client"] + 1:
        raise AssertionError(f"horizontal overflow: {dimensions}")


def run(out: Path) -> dict:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("Playwright is required", file=sys.stderr)
        return {"ok": False, "error": "playwright_missing"}
    out.mkdir(parents=True, exist_ok=True)
    Handler.calls = []
    Handler.page = live_page()
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_port}"
    observations = {"ok": False, "screenshots": [], "live_calls": []}
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()

            desktop = browser.new_page(viewport={"width": 1440, "height": 1000},
                                       device_scale_factor=1)
            desktop.set_default_timeout(7_000)
            desktop.set_default_navigation_timeout(10_000)
            desktop.emulate_media(reduced_motion="reduce")
            desktop.goto(f"{base}/work-preview?visual-history=fixture#/work/{WORK_ID}")
            desktop.get_by_text("Prototype data", exact=True).wait_for()
            desktop.get_by_role("heading", name="Visual history", exact=True).scroll_into_view_if_needed()
            fixture_timeline = out / "fixture-timeline-1440x1000.png"
            desktop.screenshot(path=fixture_timeline, full_page=True)
            observations["screenshots"].append(fixture_timeline.name)

            desktop.get_by_role("button", name="Compare with current").click()
            desktop.get_by_role("heading", name="Compare Versions").wait_for()
            split = desktop.locator('[data-vh-compare-mode="split"]')
            if split.get_attribute("aria-pressed") != "true":
                raise AssertionError("Split was not the initial comparison mode")
            difference = desktop.locator('[data-vh-compare-mode="difference"]')
            difference.focus()
            desktop.keyboard.press("Enter")
            if difference.get_attribute("aria-pressed") != "true":
                raise AssertionError("Difference mode was not keyboard operable")
            desktop.get_by_role("button", name="Overlay").click()
            desktop.locator("[data-vh-opacity]").fill("62")
            fixture_compare = out / "fixture-compare-1440x1000.png"
            desktop.screenshot(path=fixture_compare, full_page=True)
            observations["screenshots"].append(fixture_compare.name)

            desktop.get_by_role("button", name="Why did this change?").click()
            desktop.get_by_role("heading", name="Why did this change?").wait_for()
            fixture_blame = out / "fixture-agent-blame-1440x1000.png"
            desktop.screenshot(path=fixture_blame, full_page=True)
            observations["screenshots"].append(fixture_blame.name)

            desktop.get_by_role("button", name="Visual history").click()
            selected_card = desktop.locator(
                '[data-vh-version="fixture-v12"]')
            if not selected_card.evaluate(
                    "element => element === document.activeElement"):
                raise AssertionError("Visual history did not restore card focus")
            desktop.locator('[data-vh-version="fixture-v13"]').click()
            if not desktop.get_by_role(
                    "button", name="Restore", exact=True).is_disabled():
                raise AssertionError("visual-only Version exposed Restore")
            desktop.get_by_text(
                "Restore is unavailable because exact source paths were not captured.",
                exact=False,
            ).wait_for()
            fixture_degraded = out / "fixture-degraded-1440x1000.png"
            desktop.screenshot(path=fixture_degraded, full_page=True)
            observations["screenshots"].append(fixture_degraded.name)
            selected_card.click()
            desktop.get_by_role("button", name="Restore", exact=True).click()
            desktop.get_by_role("heading", name="Restore Version 12 as a new Build?").wait_for()
            fixture_confirm = out / "fixture-restore-confirm-1440x1000.png"
            desktop.screenshot(path=fixture_confirm, full_page=True)
            observations["screenshots"].append(fixture_confirm.name)
            desktop.get_by_role("button", name="Restore as new Build").click()
            desktop.get_by_role("heading", name="Restore flow completed in prototype mode").wait_for()
            if Handler.calls:
                raise AssertionError("fixture mode made a live mutation")

            compact = browser.new_page(viewport={"width": 390, "height": 844},
                                       device_scale_factor=1)
            compact.set_default_timeout(7_000)
            compact.set_default_navigation_timeout(10_000)
            compact.emulate_media(reduced_motion="reduce")
            compact.goto(f"{base}/work-preview?visual-history=fixture#/work/{WORK_ID}")
            compact.get_by_text("Prototype data", exact=True).wait_for()
            compact.get_by_role("heading", name="Visual history", exact=True).scroll_into_view_if_needed()
            check_no_horizontal_overflow(compact)
            compact_shot = out / "fixture-timeline-390x844.png"
            compact.screenshot(path=compact_shot, full_page=True)
            observations["screenshots"].append(compact_shot.name)
            compact.get_by_role("button", name="Compare with current").click()
            compact.get_by_role("heading", name="Compare Versions").wait_for()
            check_no_horizontal_overflow(compact)
            compact_compare = out / "fixture-compare-390x844.png"
            compact.screenshot(path=compact_compare, full_page=True)
            observations["screenshots"].append(compact_compare.name)

            medium = browser.new_page(viewport={"width": 768, "height": 1024},
                                      device_scale_factor=1)
            medium.set_default_timeout(7_000)
            medium.set_default_navigation_timeout(10_000)
            medium.emulate_media(reduced_motion="reduce")
            medium.goto(f"{base}/work-preview?visual-history=fixture#/work/{WORK_ID}")
            medium.get_by_text("Prototype data", exact=True).wait_for()
            medium.get_by_role(
                "heading", name="Visual history", exact=True,
            ).scroll_into_view_if_needed()
            check_no_horizontal_overflow(medium)
            medium_shot = out / "fixture-timeline-768x1024.png"
            medium.screenshot(path=medium_shot, full_page=True)
            observations["screenshots"].append(medium_shot.name)

            live = browser.new_page(viewport={"width": 1440, "height": 1000},
                                    device_scale_factor=1)
            live.set_default_timeout(7_000)
            live.set_default_navigation_timeout(10_000)
            live.emulate_media(reduced_motion="reduce")
            live.goto(f"{base}/work-preview#/work/{WORK_ID}")
            live.get_by_text("Live history", exact=True).wait_for()
            live.get_by_role("heading", name="Visual history", exact=True).scroll_into_view_if_needed()
            live.get_by_role("button", name="Restore", exact=True).click()
            live.get_by_role("button", name="Restore as new Build").click()
            live.get_by_role("heading", name="Restore Mobile review passed").wait_for()
            live_result = out / "live-restore-result-1440x1000.png"
            live.screenshot(path=live_result, full_page=True)
            observations["screenshots"].append(live_result.name)
            restore_calls = [call for call in Handler.calls
                             if call["route"].endswith("/restore")]
            if len(restore_calls) != 1 or not restore_calls[0]["body"].get("restore_token"):
                raise AssertionError(f"restore call mismatch: {restore_calls}")
            observations["live_calls"] = [
                {
                    **call,
                    "body": {
                        **call["body"],
                        **(
                            {"restore_token": "<present>"}
                            if "restore_token" in call["body"]
                            else {}
                        ),
                    },
                }
                for call in Handler.calls
            ]

            empty_page = live_page()
            empty_page["versions"] = []
            empty_page["selected_version_id"] = None
            empty_page["known_good_version_id"] = None
            empty_page["pagination"].update({"returned": 0, "total": 0})
            Handler.page = empty_page
            empty = browser.new_page(viewport={"width": 768, "height": 1024},
                                     device_scale_factor=1)
            empty.set_default_timeout(7_000)
            empty.set_default_navigation_timeout(10_000)
            empty.emulate_media(reduced_motion="reduce")
            empty.goto(f"{base}/work-preview#/work/{WORK_ID}")
            empty.get_by_role("heading", name="No visual Versions yet").wait_for()
            check_no_horizontal_overflow(empty)
            empty_shot = out / "live-empty-768x1024.png"
            empty.screenshot(path=empty_shot, full_page=True)
            observations["screenshots"].append(empty_shot.name)
            browser.close()
        observations["ok"] = True
        (out / "observations.json").write_text(
            json.dumps(observations, indent=2, sort_keys=True) + "\n")
        return observations
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    args = parser.parse_args(argv)
    result = run(args.out)
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
