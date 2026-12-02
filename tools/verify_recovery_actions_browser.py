#!/usr/bin/env python3
"""Fixture-driven browser proof for recovery actions (never a gate command).

Usage: python3 tools/verify_recovery_actions_browser.py --base-url http://localhost:4747
Playwright intercepts Agent API reads with deterministic per-case fixtures, asserts
the expected control/receipt/log state, then captures the viewport matrix.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from urllib.parse import urlsplit

CASES = (
    "retry-run", "retry-pipeline", "retry-delivery", "continue", "replan",
    "close-out", "parked", "unsafe", "inline-failure-receipt",
)
VIEWPORTS = ((1440, 900), (390, 844))

FIXTURES = {
    "retry-run": ("FAILED", "retry_run", "does not consume the automatic-fix budget"),
    "retry-pipeline": ("RECOVERY_REQUIRED", "retry_pipeline", "resume verification"),
    "retry-delivery": ("RECOVERY_REQUIRED", "retry_delivery", "reviewed candidate is intact"),
    "continue": ("RECOVERY_REQUIRED", "continue", "light blocker"),
    "replan": ("RECOVERY_REQUIRED", "replan", "behavioral or enforcement-heavy"),
    "close-out": ("FAILED", "close_out", "validated successor"),
    "parked": ("RECOVERY_REQUIRED", None, "parked by the owner"),
    "unsafe": ("RECOVERY_REQUIRED", None, "cannot be established safely"),
    "inline-failure-receipt": ("FAILED", "retry_run", "does not consume"),
}


def mission_view(case: str) -> dict:
    state, action, reason = FIXTURES[case]
    return {
        "mission_id": "M1", "state": state, "run_id": "R1",
        "mission_ref": {"id": "M1", "type": "Mission", "label": "Proof mission"},
        "goal": f"Proof {case}", "updated_at": "2026-07-20T00:00:00Z",
        "blocked_reason": "fixture recovery condition",
        "mission": {"goal": f"Proof {case}", "outcome": "Operator can recover truthfully",
                    "repository": {"root": "/fixture/repo", "base_commit": "a" * 40,
                                   "base_branch": "main"},
                    "included_scope": [], "excluded_scope": [], "writable_paths": [],
                    "success_criteria": [], "verification_commands": [], "limits": {}},
        "recovery_hint": {"recommended_action": action, "reason": reason},
        "decision_id": "APPROVAL1",
        "recovery_decision_id": "D1" if action in ("continue", "replan") else None,
        "recovery_successor": "M2" if action == "close_out" else None,
        "events": [{"kind": "mission.fixture_recovery", "at": "2026-07-20T00:00:00Z"}],
        "preflight": [],
        "usage": {}, "containment": {}, "evidence_claim": {"chain_healthy": True},
    }


def mission_summary(case: str) -> dict:
    view = mission_view(case)
    action = FIXTURES[case][1]
    view["decision_id"] = "D1" if action in ("continue", "replan") else None
    view["superseded_by"] = "M2" if action == "close_out" else None
    view.pop("recovery_decision_id")
    view.pop("recovery_successor")
    return view


def decision_fixture(case: str) -> list[dict]:
    if case not in ("continue", "replan"):
        return []
    action = FIXTURES[case][1]
    return [{"decision_id": "D1", "mission_id": "M1",
             "kind": "fix_exhausted_disposition",
             "title": "Choose recovery", "question": "Choose recovery",
             "options": ["continue", "park", "replan"],
             "recovery_hint": {"recommended_action": action,
                               "reason": FIXTURES[case][2]},
             "why_now": "Automatic fixes are exhausted",
             "consequence_if_ignored": "Mission waits", "default": "park"}]


def assert_case(page, case: str) -> None:
    state, action, reason = FIXTURES[case]
    page.locator("#workbench:not(.hidden)").wait_for()
    assert page.locator("#wb-body").get_by_text(reason, exact=False).count() == 1
    labels = {"retry_run": "Retry run", "retry_pipeline": "Resume pipeline",
              "retry_delivery": "Retry delivery", "continue": "Continue",
              "replan": "Replan", "close_out": "Close out"}
    primary = page.locator("#wb-actions button.primary")
    if action:
        assert primary.count() == 1
        assert primary.inner_text() == labels[action]
    else:
        assert primary.count() == 0
    card = page.locator("#missions .card").filter(has_text=reason)
    assert card.count() == 1
    assert card.locator("button.primary").count() == (1 if action else 0)
    if case in ("continue", "replan"):
        decision = page.locator("#decisions .decision-card")
        assert decision.locator(".actions button").count() == 1
        assert decision.locator(".actions button").inner_text() == labels[action]
    if case == "inline-failure-receipt":
        primary.click()
        page.locator("#wb-receipt").get_by_text("proof.retry_failed", exact=False).wait_for()
    elif action:
        primary.click()
        page.locator("#wb-receipt").get_by_text("accepted", exact=False).wait_for()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--out", type=Path,
                        default=Path("docs/design/recovery-actions-proof/screenshots"))
    args = parser.parse_args()
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise SystemExit("Playwright is required for this external proof step") from exc
    args.out.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        for width, height in VIEWPORTS:
            for case in CASES:
                page = browser.new_page(viewport={"width": width, "height": height})
                posts = []

                def route_api(route, case=case):
                    request = route.request
                    path = urlsplit(request.url).path
                    if request.method == "POST":
                        posts.append((path, request.post_data_json or {}))
                        if case == "inline-failure-receipt":
                            route.fulfill(status=409, content_type="application/json",
                                          body=json.dumps({"error": {
                                              "code": "proof.retry_failed",
                                              "detail": "deterministic fixture"}}))
                        else:
                            route.fulfill(content_type="application/json",
                                          body=json.dumps({"accepted": True}))
                        return
                    if path == "/api/v1/missions/M1": value = mission_view(case)
                    elif path == "/api/v1/missions/M1/stream": value = ["humanized fixture tail"]
                    elif path == "/api/v1/missions":
                        value = {"missions": [mission_summary(case)],
                                 "pagination": {"total": 1, "has_more": False,
                                                "next_cursor": None}}
                    elif path == "/api/v1/decisions": value = decision_fixture(case)
                    elif path.startswith("/api/v1/history"): value = {"results": [], "match_count": 0}
                    else: value = []
                    route.fulfill(content_type="application/json", body=json.dumps(value))

                page.route("**/api/v1/**", route_api)
                page.goto(f"{args.base_url}/#mission-M1")
                assert_case(page, case)
                if FIXTURES[case][1]:
                    assert len(posts) == 1, f"{case}: expected one request, got {posts}"
                    expected = {
                        "retry_run": ("/api/v1/missions/M1/retry-run", {}),
                        "retry_pipeline": ("/api/v1/missions/M1/retry-pipeline", {}),
                        "retry_delivery": ("/api/v1/missions/M1/retry-delivery", {}),
                        "continue": ("/api/v1/decisions/D1/answer", {"choice": "continue"}),
                        "replan": ("/api/v1/decisions/D1/answer", {"choice": "replan"}),
                        "close_out": ("/api/v1/missions/M1/cancel", {
                            "superseded_by": "M2", "reason": "Superseded by M2"}),
                    }[FIXTURES[case][1]]
                    assert posts[0] == expected, (case, posts[0], expected)
                page.screenshot(path=args.out / f"{case}-{width}x{height}.png",
                                full_page=True)
                page.close()
        browser.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
