#!/usr/bin/env python3
"""Browser proof for the Builds lineage control.

Serves the production Work assets behind a deterministic lineage fixture
(one landed successor with two folded earlier attempts) and exercises the
control end to end: control inventory, pointer click and keyboard toggle on
the disclosure summary, the observed effect (attempt rows revealed and
hidden), and the resulting state (navigation to a folded attempt's Build
detail). Observations and screenshots are written outside the repository.

This runner is an operator handoff after delivery; it is never a
verification command and no browser starts during contained verification.

Usage:
    python3 tools/verify_builds_lineage_browser.py [--out DIR]

Requires Playwright (`pip install playwright && playwright install chromium`).
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from verify_work_browser import CONTENT_TYPES, Handler as WorkHandler

REPO_ROOT = Path(__file__).resolve().parents[1]
WEB_ROOT = REPO_ROOT / "agentos" / "web"
VIEWPORTS = (("desktop", 1440, 900), ("mobile", 390, 844))
REPOSITORY = {"root": "/repos/app", "slug": "acme/app"}
SUCCESSOR_ID = "M-LINEAGE-3"
ATTEMPT_IDS = ("M-LINEAGE-1", "M-LINEAGE-2")


def _summary(build_id, title, state, detail, updated, **extra):
    return {
        "id": build_id, "title": title, "repository": REPOSITORY,
        "state": state, "activity_label": state, "state_detail": detail,
        "start_waiting": False, "needs_you": False, "updated_at": updated,
        "source_work_id": None, **extra,
    }


ATTEMPTS = [
    _summary(ATTEMPT_IDS[0], "Fold Builds lineage", "Couldn’t finish",
             "This Build ended without a finished result.",
             "2026-08-10T18:00:00Z", superseded_by=ATTEMPT_IDS[1]),
    _summary(ATTEMPT_IDS[1], "Fold Builds lineage", "Stopped",
             "This Build was stopped.", "2026-08-11T09:00:00Z",
             superseded_by=SUCCESSOR_ID),
]
SUCCESSOR = _summary(
    SUCCESSOR_ID, "Fold Builds lineage", "Finished",
    "The result is recorded as merged.", "2026-08-12T10:00:00Z",
    superseded_by=None, lineage={"count": 2, "builds": ATTEMPTS})
PLAIN = _summary(
    "M-PLAIN", "Refresh the Library index", "Building",
    "Agent OS is moving this Build forward.", "2026-08-12T11:00:00Z",
    superseded_by=None)
BUILDS_PAGE = {
    "builds": [PLAIN, SUCCESSOR],
    "pagination": {"limit": 20, "returned": 2, "total": 2, "next_cursor": None},
}


def _detail(summary):
    return {
        **summary, "goal": summary["title"], "source_work": None,
        "current_action": None, "chronology": [], "stage_progress": None,
        "proof": {}, "proof_spine": [], "recovery": {}, "operator": {},
        "start_ready": False, "intent_trace": None,
    }


DETAILS = {row["id"]: _detail(row) for row in (*ATTEMPTS, SUCCESSOR, PLAIN)}


class FixtureServer(ThreadingHTTPServer):
    def __init__(self, address, handler):
        super().__init__(address, handler)
        self.unknown_routes: list[str] = []


class Handler(WorkHandler):
    """The Work proof's fixture handler, serving this control's routes."""

    def do_GET(self):
        route = urlsplit(self.path).path
        if route == "/api/v1/builds":
            return self._json(BUILDS_PAGE)
        if route.startswith("/api/v1/builds/"):
            detail = DETAILS.get(route.rsplit("/", 1)[-1])
            if detail is None:
                return self._json({"error": "build.not_found"}, 404)
            return self._json(detail)
        if route.startswith("/api/"):
            self.server.unknown_routes.append(route)
            return self._json({"error": "proof.unstubbed_route"}, 404)
        name = "work.html" if route in ("/", "/work", "/work/") else route.lstrip("/")
        path = (WEB_ROOT / name).resolve()
        if WEB_ROOT.resolve() not in path.parents or not path.is_file():
            return self._send(b"not found", "text/plain", 404)
        return self._send(
            path.read_bytes(),
            CONTENT_TYPES.get(path.suffix, "application/octet-stream"))


def _output_dir(raw: str | None) -> Path:
    if raw is None:
        return Path(tempfile.mkdtemp(prefix="agentos-builds-lineage-proof-"))
    out = Path(raw).expanduser().resolve()
    if REPO_ROOT in out.parents or out == REPO_ROOT:
        raise SystemExit("--out must point outside the repository")
    out.mkdir(parents=True, exist_ok=True)
    return out


def _inventory(page) -> dict:
    rows = page.locator(".builds-list > li")
    successor = page.locator(f'button.build-row[data-build-id="{SUCCESSOR_ID}"]')
    disclosure = page.locator(f'details.build-lineage[data-lineage-for="{SUCCESSOR_ID}"]')
    return {
        "top_level_rows": rows.count(),
        "top_level_ids": page.locator(".builds-list > li > button.build-row")
            .evaluate_all("nodes => nodes.map(n => n.dataset.buildId)"),
        "badge_copy": successor.locator(".build-lineage-badge").inner_text(),
        "disclosure_count": disclosure.count(),
        "disclosure_is_sibling_of_button": disclosure.evaluate(
            "node => node.previousElementSibling?.matches('button.build-row') === true"),
        "disclosure_inside_button": disclosure.evaluate(
            "node => node.closest('button') !== null"),
        "disclosure_open_initially": disclosure.evaluate("node => node.open"),
        "summary_copy": disclosure.locator("summary").inner_text(),
        "attempt_rows": disclosure.locator("button.build-lineage-row").count(),
        "attempt_ids": disclosure.locator("button.build-lineage-row")
            .evaluate_all("nodes => nodes.map(n => n.dataset.buildId)"),
        "attempt_states": disclosure.locator("button.build-lineage-row .build-state")
            .evaluate_all("nodes => nodes.map(n => n.textContent)"),
        "attempt_rows_visible": disclosure.locator("button.build-lineage-row")
            .first.is_visible(),
    }


def _exercise(page, base: str, viewport: str, out: Path) -> dict:
    page.goto(f"{base}/work#/builds")
    page.wait_for_selector(f'button.build-row[data-build-id="{SUCCESSOR_ID}"]')
    observation = {"viewport": viewport, "inventory": _inventory(page)}
    page.screenshot(path=str(out / f"lineage-{viewport}-collapsed.png"), full_page=True)
    disclosure = page.locator(f'details.build-lineage[data-lineage-for="{SUCCESSOR_ID}"]')
    summary = disclosure.locator("summary")

    summary.click()
    page.wait_for_function(
        f'document.querySelector(\'details.build-lineage[data-lineage-for="{SUCCESSOR_ID}"]\').open')
    observation["pointer_toggle"] = {
        "open_after_click": disclosure.evaluate("node => node.open"),
        "attempt_rows_visible": disclosure.locator("button.build-lineage-row").first.is_visible(),
    }
    page.screenshot(path=str(out / f"lineage-{viewport}-expanded.png"), full_page=True)

    summary.focus()
    page.keyboard.press("Enter")
    page.wait_for_function(
        f'!document.querySelector(\'details.build-lineage[data-lineage-for="{SUCCESSOR_ID}"]\').open')
    closed = disclosure.evaluate("node => node.open")
    page.keyboard.press("Space")
    page.wait_for_function(
        f'document.querySelector(\'details.build-lineage[data-lineage-for="{SUCCESSOR_ID}"]\').open')
    observation["keyboard_toggle"] = {
        "closed_by_enter": closed is False,
        "reopened_by_space": disclosure.evaluate("node => node.open"),
        "attempt_rows_visible": disclosure.locator("button.build-lineage-row").first.is_visible(),
    }

    disclosure.locator(f'button.build-lineage-row[data-build-id="{ATTEMPT_IDS[0]}"]').click()
    page.wait_for_url(f"{base}/work#/builds/{ATTEMPT_IDS[0]}")
    page.wait_for_selector(".build-detail")
    observation["navigation"] = {
        "hash": page.evaluate("location.hash"),
        "detail_state": page.locator(".build-detail .build-state").first.inner_text(),
        "detail_title": page.title(),
    }
    page.screenshot(path=str(out / f"lineage-{viewport}-attempt-detail.png"), full_page=True)
    return observation


def _verdict(observations: list[dict], unknown_routes: list[str]) -> list[str]:
    failures = []
    for item in observations:
        inv, tag = item["inventory"], item["viewport"]
        checks = {
            "two top-level rows": inv["top_level_rows"] == 2,
            "folded attempts absent from top level": inv["top_level_ids"] == ["M-PLAIN", SUCCESSOR_ID],
            "badge copy": inv["badge_copy"] == "2 earlier attempts",
            "one disclosure": inv["disclosure_count"] == 1,
            "disclosure adjacent to button": inv["disclosure_is_sibling_of_button"],
            "disclosure not nested in button": not inv["disclosure_inside_button"],
            "collapsed by default": not inv["disclosure_open_initially"] and not inv["attempt_rows_visible"],
            "attempt rows oldest first": inv["attempt_ids"] == list(ATTEMPT_IDS),
            "attempt states truthful": inv["attempt_states"] == ["Couldn’t finish", "Stopped"],
            "pointer click reveals rows": item["pointer_toggle"]["open_after_click"]
                and item["pointer_toggle"]["attempt_rows_visible"],
            "keyboard toggles": item["keyboard_toggle"]["closed_by_enter"]
                and item["keyboard_toggle"]["reopened_by_space"],
            "attempt row navigates to its Build": item["navigation"]["hash"]
                == f"#/builds/{ATTEMPT_IDS[0]}",
            "attempt detail keeps its own state": item["navigation"]["detail_state"]
                == "Couldn’t finish",
        }
        failures.extend(f"{tag}: {name}" for name, ok in checks.items() if not ok)
    return failures


def run(out: Path) -> int:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("Playwright is required: pip install playwright && "
              "playwright install chromium", file=sys.stderr)
        return 2
    server = FixtureServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    observations = []
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            for name, width, height in VIEWPORTS:
                context = browser.new_context(viewport={"width": width, "height": height})
                page = context.new_page()
                observations.append(_exercise(page, base, name, out))
                context.close()
            browser.close()
    finally:
        server.shutdown()
    failures = _verdict(observations, server.unknown_routes)
    report = {
        "fixture": BUILDS_PAGE,
        "observations": observations,
        "unstubbed_api_routes": sorted(set(server.unknown_routes)),
        "omissions": ["screen reader", "touch", "reduced motion"],
        "failures": failures,
    }
    (out / "observations.json").write_text(json.dumps(report, indent=2) + "\n")
    print(f"Builds lineage proof: {'PASS' if not failures else 'FAIL'} · {out}")
    for failure in failures:
        print(f"- {failure}")
    return 1 if failures else 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", help="proof directory outside the repository")
    args = parser.parse_args(argv)
    return run(_output_dir(args.out))


if __name__ == "__main__":
    raise SystemExit(main())
