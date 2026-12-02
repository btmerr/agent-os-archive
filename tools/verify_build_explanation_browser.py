#!/usr/bin/env python3
"""Browser proof for the Build detail "What happened" section.

Serves the production Work assets behind one Build parked by a red
pre-landing gate. The explanation payload is produced by the real server
projection (agentos.build_explanation.project_explanation) from in-memory
schema-fixture records, so the page renders the exact response shape. The
proof checks the collapsed default, pointer and keyboard toggles, the failed
module and next action, "not recorded" for unknown values, the error and
retry path, and a second Build whose failed checks show each command's
diagnosis, exit code and output tail. Observations and screenshots (1440 and 390 px) are written
outside the repository.

This runner is an operator handoff after delivery; it is never a
verification command and no browser starts during contained verification.

Usage:
    python3 tools/verify_build_explanation_browser.py [--out DIR]

Requires Playwright (`pip install playwright && playwright install chromium`).
"""

from __future__ import annotations

import argparse
import json
import sys
import threading
from pathlib import Path
from types import SimpleNamespace as Record
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from agentos.build_explanation import project_explanation  # noqa: E402
from verify_builds_lineage_browser import (  # noqa: E402
    DETAILS, VIEWPORTS, FixtureServer, Handler as LineageHandler, _output_dir, _summary)

BUILD_ID = "M-EXPLAIN"
REASON = "Pre-landing gate failed: tools/postgres_delivery_settlement_proof.py"
HINT = (REASON + ". Agent OS did not merge the pull request and will not retry the merge "
        "automatically. Fix the failure on main or in a superseding Build, or cancel this Build.")


def node(at, payload, node_id="node"):
    return Record(id=node_id, created_at=at, payload=payload)


DETAIL = {**DETAILS["M-PLAIN"], **_summary(
    BUILD_ID, "Explain a parked Build", "Ready to review",
    "The draft pull request is ready for your review.", "2026-09-25T10:20:00Z"),
    "recovery": {"reason": REASON, "hint": HINT}}
RUN = Record(
    run=node("2026-09-25T10:01:00Z", {"engine": "claude", "execution_host": "local"}, "R-1"),
    events=[node("2026-09-25T10:01:00Z", {"kind": "run.started", "at": "2026-09-25T10:01:00Z"})],
    usage_event=None,
    evidence=[node("2026-09-25T10:09:00Z", {"passed": True, "observations": [{}, {}]})],
    reviews=[node("2026-09-25T10:12:00Z", {"approve": True, "reviewer_engine": "codex",
                                           "usage_observations": [{"engine": "codex", "tokens": 4100}]})],
    pull_requests=[node("2026-09-25T10:13:00Z", {"url": "https://github.com/acme/app/pull/9"})])
BUNDLE = Record(
    mission=node("2026-09-25T09:58:00Z", {}),
    events=[node("2026-09-25T10:00:00Z", {"kind": "workflow.transition", "state": "APPROVED",
                                          "trigger": "approve", "actor": "owner"})],
    runs=[RUN],
    receipts=[node("2026-09-25T10:15:00Z", {
        "effect": "prospective_merge_gate", "disposition": "verification_failed",
        "failed_modules": ["tools/postgres_delivery_settlement_proof.py"]})])
EXPLANATION = project_explanation(DETAIL, BUNDLE, [
    {"phase": "reserved", "attempt_id": "A-1", "recorded_at": "2026-09-25T10:14:00Z"},
    {"phase": "aborted", "attempt_id": "A-1", "recorded_at": "2026-09-25T10:15:30Z"}])

# A second Build whose checks failed: one command per diagnosis category.
CHECKS_ID = "M-CHECKS"
IGNORED = ("cannot bind original candidate identity: candidate worktree has ignored content "
           "outside exact HEAD: apps/control-center/dist-preview/")
CHECKS_DETAIL = {**DETAILS["M-PLAIN"], **_summary(
    CHECKS_ID, "Add a preview build", "Needs attention", "Checks failed.", "2026-09-26T00:30:00Z"),
    "recovery": {"reason": "Verification failed"}}
CHECKS_BUNDLE = Record(
    mission=node("2026-09-26T00:20:00Z", {}), events=[], receipts=[], runs=[Record(
        run=node("2026-09-26T00:21:00Z", {"engine": "codex"}, "R-2"), events=[], usage_event=None,
        reviews=[], pull_requests=[], evidence=[node("2026-09-26T00:26:00Z", {"passed": False, "observations": [
            {"argv": ["pnpm", "--dir", "apps/control-center", "preview:fixtures"], "exit_code": 126,
             "stderr_tail": f"{IGNORED}\n{IGNORED.replace('bind original', 'validate')}\n"},
            {"argv": ["pnpm", "install", "--offline"], "exit_code": 1,
             "stderr_tail": " ERROR  fetch failed\nFor help, run: pnpm help install\n"},
            {"argv": ["uv", "run", "pytest", "-q"], "exit_code": 1, "stdout_tail": "\n".join(
                ["." * 72 + " [ 98%]"] * 3 + ["FAILED tests/test_orders.py::test_limit_order_rounds - "
                                              "AssertionError: assert 10.01 == 10.0", "1 failed, 511 passed in 4.21s"])},
            {"argv": ["pnpm", "test"], "exit_code": 0, "stdout_tail": "20 passed"}]})])])
CHECKS = project_explanation(CHECKS_DETAIL, CHECKS_BUNDLE)
ROUTES = {f"/api/v1/builds/{BUILD_ID}": DETAIL, f"/api/v1/builds/{CHECKS_ID}": CHECKS_DETAIL,
          f"/api/v1/builds/{CHECKS_ID}/explanation": CHECKS}


class Handler(LineageHandler):
    def do_GET(self):
        route = urlsplit(self.path).path
        if route in ROUTES:
            return self._json(ROUTES[route])
        if route == f"/api/v1/builds/{BUILD_ID}/explanation":
            self.server.explanation_requests += 1
            if self.server.fail_next:
                self.server.fail_next = False
                return self._json({"error": "proof.unavailable"}, 503)
            return self._json(EXPLANATION)
        return super().do_GET()


def _exercise(page, base, server, viewport, out):
    server.fail_next = viewport == "mobile"
    page.goto(f"{base}/work#/builds/{BUILD_ID}")
    page.wait_for_selector("#build-explanation")
    details, summary = page.locator("#build-explanation"), page.locator("#build-explanation summary")
    observed = {"viewport": viewport, "collapsed": not details.evaluate("n => n.open"),
                "requests_before_open": server.explanation_requests}
    summary.click()
    if viewport == "mobile":
        page.wait_for_selector("#retry-explanation")
        observed["error_copy"] = page.locator("#build-explanation-body [role=alert]").inner_text()
        page.screenshot(path=str(out / f"explanation-{viewport}-error.png"), full_page=True)
        page.locator("#retry-explanation").click()
    page.wait_for_selector(".explanation-timeline")
    body = page.locator("#build-explanation-body")
    observed.update({
        "steps": page.locator(".explanation-timeline li").evaluate_all("n => n.map(x => x.dataset.step)"),
        "now": page.locator(".explanation-now").inner_text(),
        "not_recorded": body.inner_text().count("not recorded"),
        "zero_cost_shown": "$0.00" in body.inner_text(),
        "overflow": page.evaluate("document.documentElement.scrollWidth > innerWidth"),
    })
    details.evaluate("n => n.scrollIntoView()")
    page.screenshot(path=str(out / f"explanation-{viewport}-open.png"), full_page=True)
    summary.evaluate("n => scrollTo({top: n.getBoundingClientRect().top + scrollY - 72, behavior: 'instant'})")
    page.screenshot(path=str(out / f"explanation-{viewport}-section.png"))
    summary.focus()
    page.keyboard.press("Enter")
    observed["closed_by_enter"] = not details.evaluate("n => n.open")
    page.keyboard.press("Space")
    observed["reopened_by_space"] = details.evaluate("n => n.open")
    observed["requests_total"] = server.explanation_requests
    return observed


def _exercise_checks(page, base, viewport, out):
    page.goto(f"{base}/work#/builds/{CHECKS_ID}")
    page.locator("#build-explanation summary").click()
    page.wait_for_selector(".verification-failures")
    failures = page.locator(".verification-failures > li")
    observed = {
        "viewport": viewport, "now": page.locator(".explanation-now").inner_text(),
        "categories": failures.evaluate_all("n => n.map(x => x.dataset.category)"),
        "argv": page.locator(".failure-argv").all_inner_texts(),
        "tails": page.locator(".failure-tail").all_inner_texts(),
        "overflow": page.evaluate("document.documentElement.scrollWidth > innerWidth")}
    for name, target in (("now", page.locator(".explanation-now")), ("checks", failures.first)):
        target.evaluate("n => scrollTo({top: n.getBoundingClientRect().top + scrollY - 120, behavior: 'instant'})")
        page.screenshot(path=str(out / f"explanation-{viewport}-{name}.png"))
    return observed


def _checks_verdict(item):
    checks = {
        "diagnosis summary in Now": CHECKS["now"]["verification"]["summary"] in item["now"],
        "fitting next step in Now": "Fix Agent OS, then retest" in item["now"],
        "one entry per failed command": item["categories"] == ["platform", "environment", "candidate"],
        "argv and output tails shown": "pnpm install --offline" in item["argv"]
        and any("AssertionError" in text for text in item["tails"]),
        "no horizontal overflow": not item["overflow"],
    }
    return [f"{item['viewport']} checks: {name}" for name, ok in checks.items() if not ok]


def _verdict(items):
    failures = []
    for item in items:
        checks = {
            "collapsed and not fetched by default": item["collapsed"] and item["requests_before_open"] == 0,
            "server order kept": item["steps"] == [step["kind"] for step in EXPLANATION["timeline"]],
            "failed module named": "tools/postgres_delivery_settlement_proof.py" in item["now"],
            "recorded next action shown": "will not retry the merge" in item["now"],
            "unknowns shown as not recorded": item["not_recorded"] >= 3,
            "unknown cost never zero": not item["zero_cost_shown"],
            "no horizontal overflow": not item["overflow"],
            "keyboard toggles": item["closed_by_enter"] and item["reopened_by_space"],
        }
        if item["viewport"] == "mobile":
            checks["error then retry"] = "could not be loaded" in item.get("error_copy", "")
        failures += [f"{item['viewport']}: {name}" for name, ok in checks.items() if not ok]
    return failures


def run(out: Path) -> int:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("Playwright is required: pip install playwright && playwright install chromium",
              file=sys.stderr)
        return 2
    server = FixtureServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    observations = []
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            for name, width, height in VIEWPORTS:
                server.explanation_requests = 0
                context = browser.new_context(viewport={"width": width, "height": height})
                observations.append(_exercise(context.new_page(), base, server, name, out))
                observations.append(_exercise_checks(context.new_page(), base, name, out))
                context.close()
            browser.close()
    finally:
        server.shutdown()
    failures = _verdict(observations[0::2]) + [
        failure for item in observations[1::2] for failure in _checks_verdict(item)]
    (out / "observations.json").write_text(json.dumps({
        "explanation": EXPLANATION, "checks_explanation": CHECKS, "observations": observations,
        "unstubbed_api_routes": sorted(set(server.unknown_routes)),
        "omissions": ["screen reader", "touch", "reduced motion"], "failures": failures},
        indent=2) + "\n")
    status = "FAIL" if failures else "PASS"
    print("\n".join([f"Build explanation proof: {status} · {out}", *(f"- {item}" for item in failures)]))
    return int(bool(failures))


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--out", help="proof directory outside the repository")
    raise SystemExit(run(_output_dir(cli.parse_args().out)))
