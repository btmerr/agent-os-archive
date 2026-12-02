#!/usr/bin/env python3
"""Interaction proof for the /settings policy control panel (M4).

Self-contained: starts a real ThreadingHTTPServer against a temporary state
root and a disposable native PostgreSQL store (same harness style as
tests/test_settings_page.py), fetches /settings, and exercises the API behind
every control kind:

  * bool toggle
  * int set
  * enum set
  * globs set
  * safety-floor rejection
  * unknown-key rejection

Prints one PASS/FAIL line per check and exits non-zero on any failure.
Not a canonical-suite dependency — the suite covers route/CSRF/fields;
this is the operate-every-control artifact the plan requires.
"""

from __future__ import annotations

from contextlib import ExitStack
import json
import os
import shutil
import sys
import tempfile
import threading
import traceback
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PROOF_OUT = ROOT / "docs" / "design" / "settings-proof"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agentos.policy import ERR_SAFETY_FLOOR, ERR_UNKNOWN_KEY, reset_store  # noqa: E402
from agentos.server import Jobs, make_handler  # noqa: E402
from agentos.service import MissionService  # noqa: E402

try:
    from tests.test_service_loop import (  # noqa: E402
        APPROVE_REVIEW, StubEngine, StubOracle, _git, proposal)
except ModuleNotFoundError:
    from test_service_loop import (  # type: ignore  # noqa: E402
        APPROVE_REVIEW, StubEngine, StubOracle, _git, proposal)


class Results:
    def __init__(self) -> None:
        self.rows: list[tuple[bool, str]] = []

    def check(self, name: str, ok: bool, detail: str = "") -> None:
        self.rows.append((ok, name if not detail else f"{name}: {detail}"))
        tag = "PASS" if ok else "FAIL"
        print(f"{tag}  {name}" + (f" — {detail}" if detail else ""))

    @property
    def failed(self) -> int:
        return sum(1 for ok, _ in self.rows if not ok)


def _request(port: int, path: str, *, method: str = "GET",
             body: dict | None = None, headers: dict | None = None):
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}",
        method=method,
        data=json.dumps(body).encode() if body is not None else None,
        # The native store serves only the host's linked browser login, which
        # the Tailscale proxy names on every request.
        headers={"Tailscale-User-Login": "brian@github", **(headers or {})},
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as err:
        return err.code, dict(err.headers), err.read()


def _csrf(token: str = "settings-proof") -> dict:
    return {
        "Cookie": f"agentos_csrf={token}",
        "X-Agentos-Csrf": token,
        "Content-Type": "application/json",
    }


def _browser_proof(port: int, results: Results) -> None:
    """Exercise the rendered controls and capture representative layouts."""
    from playwright.sync_api import sync_playwright

    cached = sorted(Path.home().glob(
        "Library/Caches/ms-playwright/chromium_headless_shell-*/chrome-mac/headless_shell"),
        reverse=True)
    candidates = [*cached,
        Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
        Path("/Applications/Chromium.app/Contents/MacOS/Chromium")]
    candidates.extend(Path(path) for path in (
        shutil.which("chromium"), shutil.which("google-chrome")) if path)
    chrome = next((path for path in candidates if path.exists()), None)
    if not chrome:
        results.check("browser proof available", False, "Chromium not found")
        return

    PROOF_OUT.mkdir(parents=True, exist_ok=True)
    observations = []
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path=str(chrome), args=["--no-sandbox", "--disable-gpu"])
        try:
            for width, height in ((1440, 900), (390, 844)):
                context = browser.new_context(
                    viewport={"width": width, "height": height},
                    reduced_motion="reduce",
                    extra_http_headers={"Tailscale-User-Login": "brian@github"})
                page = context.new_page()
                page_errors = []
                page.on("pageerror", lambda error: page_errors.append(str(error)))
                page.goto(f"http://127.0.0.1:{port}/settings",
                          wait_until="domcontentloaded")
                page.locator(".row").first.wait_for(timeout=5000)
                row_count = page.locator(".row").count()
                search = page.locator("#policy-search")
                search.fill("github.automerge")
                page.locator("#match-status", has_text="1 setting shown").wait_for()
                one_search_result = page.locator(".row:visible").count() == 1
                page.keyboard.press("Meta+k")
                search_focused = search.evaluate(
                    "node => document.activeElement === node")
                page.keyboard.press("Escape")
                search_cleared = search.input_value() == ""
                page.locator("#category-filter").select_option("safety")
                safety_count = page.locator(".cat:visible .row:visible").count()
                page.locator("#category-filter").select_option("")

                reset = page.locator(".reset-default:visible").first
                reset_key = reset.get_attribute("data-reset-key")
                reset.click()
                page.locator(
                    f'[data-reset-key="{reset_key}"]',
                ).wait_for(state="hidden", timeout=5000)
                page.locator("#status", has_text=f"saved · {reset_key}").wait_for(
                    timeout=5000)
                reset_confirmed = True

                invalid_key = "notify.digest_max_count"
                number = page.locator(f'[data-key-input="{invalid_key}"]')
                minimum = int(number.get_attribute("min") or "0")
                number.evaluate(
                    "(node, value) => { node.value = value; "
                    "node.dispatchEvent(new Event('change', {bubbles:true})); }",
                    str(minimum - 1))
                page.wait_for_function(
                    "args => document.querySelector(`[data-key-input=\"${args.key}\"]`)"
                    ".value === args.value",
                    arg={"key": invalid_key, "value": str(minimum)})
                clamped_value_confirmed = page.locator(
                    f'[data-key-input="{invalid_key}"]').input_value() == str(minimum)
                number = page.locator(f'[data-key-input="{invalid_key}"]')
                number.evaluate(
                    "node => { node.value = ''; "
                    "node.dispatchEvent(new Event('change', {bubbles:true})); }")
                local_error_visible = page.locator(
                    f'[data-err-for="{invalid_key}"]',
                    has_text="policy.type_mismatch").count() == 1
                empty_value_restored = number.input_value() == str(minimum)
                no_overflow = page.evaluate(
                    "document.documentElement.scrollWidth <= window.innerWidth + 1")
                min_control_height = page.locator(
                    "[data-key-input]").first.evaluate(
                    "node => node.getBoundingClientRect().height")
                first_row = page.locator(".row:visible").first
                first_control = first_row.locator(".control")
                first_details = first_row.locator(".row-details")
                first_summary = first_details.locator("summary")
                first_description = first_details.locator(".desc")
                compact_disclosure = width <= 560
                disclosure_matches_viewport = (
                    first_summary.is_visible() == compact_disclosure)
                if compact_disclosure:
                    control_before_details = (
                        first_control.bounding_box()["y"]
                        < first_summary.bounding_box()["y"])
                    description_collapsed = not first_description.is_visible()
                    first_summary.click()
                    description_revealed = first_description.is_visible()
                    first_summary.click()
                else:
                    control_before_details = True
                    description_collapsed = True
                    description_revealed = first_description.is_visible()
                page.locator(
                    "#status", has_text=f"{row_count} settings available",
                ).wait_for(timeout=4000)
                calm_status = page.locator(
                    "#status", has_text=f"{row_count} settings available",
                ).count() == 1
                page.evaluate("window.scrollTo(0, 0)")
                page.screenshot(
                    path=str(PROOF_OUT / f"settings-{width}x{height}.png"),
                    animations="disabled")
                row = {
                    "viewport": f"{width}x{height}",
                    "row_count": row_count,
                    "search_single_result": one_search_result,
                    "search_shortcut_focus": search_focused,
                    "escape_clears_search": search_cleared,
                    "safety_filter_count": safety_count,
                    "reset_confirmed": reset_confirmed,
                    "clamped_value_confirmed": clamped_value_confirmed,
                    "empty_value_restored": empty_value_restored,
                    "local_error_visible": local_error_visible,
                    "no_horizontal_overflow": no_overflow,
                    "minimum_control_height": min_control_height,
                    "compact_disclosure": compact_disclosure,
                    "disclosure_matches_viewport": disclosure_matches_viewport,
                    "control_before_details": control_before_details,
                    "description_collapsed": description_collapsed,
                    "description_revealed": description_revealed,
                    "calm_status_after_save": calm_status,
                    "page_errors": page_errors,
                }
                observations.append(row)
                ok = (row_count == 52 and one_search_result and search_focused
                      and search_cleared and safety_count > 0 and reset_confirmed
                      and clamped_value_confirmed and empty_value_restored
                      and local_error_visible and no_overflow
                      and min_control_height >= 44
                      and disclosure_matches_viewport
                      and control_before_details and description_collapsed
                      and description_revealed and calm_status and not page_errors)
                results.check(f"rendered settings {width}×{height}", ok,
                              json.dumps(row, sort_keys=True))
                context.close()
        finally:
            browser.close()
    (PROOF_OUT / "observations.json").write_text(
        json.dumps({"physical_device": False, "runtime": observations}, indent=2)
        + "\n")


def main() -> int:
    from psycopg.conninfo import make_conninfo

    from agentos.storage.blobs import BlobStore
    from agentos.storage.database import Database
    from agentos.storage.identity import IdentityAdmin
    from agentos.storage.project_graph import ProjectGraph
    from agentos.storage.runtime import http_authority
    from agentos.storage.service import PostgresServicePersistence
    from tests.native_case import postgres_binaries
    from tools.postgres_rehearsal import native_fixture, scoped_identity

    results = Results()
    resources = ExitStack()
    try:
        root = Path(resources.enter_context(tempfile.TemporaryDirectory(
            prefix="agentos-settings-proof-"))).resolve()
        state = root / "state"
        state.mkdir()
        repo = root / "repo"
        repo.mkdir()
        _git(repo, "init", "-b", "main")
        (repo / "README.md").write_text("settings-proof\n")
        _git(repo, "add", "-A")
        _git(repo, "-c", "user.name=t", "-c", "user.email=t@t",
             "commit", "-qm", "init")

        prev_state = os.environ.get("AGENTOS_STATE_ROOT")
        os.environ["AGENTOS_STATE_ROOT"] = str(state)
        reset_store()

        dsn, admin = resources.enter_context(native_fixture(postgres_binaries()))
        scope, _reader, project, _private = scoped_identity(admin, "settings proof")
        database = Database(make_conninfo(dsn, user="aos_runtime"))
        resources.callback(database.close)
        graph = ProjectGraph(database, scope, project)
        persistence = PostgresServicePersistence(
            graph, blobs=BlobStore(root / "blobs"),
            host=IdentityAdmin(admin).host(scope.workspace, "settings proof"),
            notification_channels=[])
        resources.callback(persistence.notifier.close)
        service = MissionService(
            graph, state_root=state, persistence=persistence,
            oracle_transports={
                "stub": StubOracle("stub", [proposal() for _ in range(2)]),
                "reviewer": StubOracle("reviewer", [APPROVE_REVIEW]),
            },
            engines={"stub": StubEngine("true")},
        )
        jobs = Jobs()
        # The native browser owner is the one login the host links explicitly.
        graph.runtime_config = {"browser_login": "brian@github"}
        handler = make_handler(service, jobs, ts_identity="brian@github",
                               **http_authority(graph))
        resources.callback(handler.close_contexts)
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        try:
            # -- page delivery ---------------------------------------------
            status, headers, body = _request(port, "/settings")
            results.check(
                "GET /settings → 200",
                status == 200,
                f"status={status}")
            results.check(
                "GET /settings sets CSRF cookie",
                "agentos_csrf=" in headers.get("Set-Cookie", ""),
                headers.get("Set-Cookie", "")[:80])
            results.check(
                "GET /settings body is settings page",
                b"SETTINGS" in body.upper() and b"/api/v1/policy" in body)

            # -- projection shape ------------------------------------------
            status, _, raw = _request(port, "/api/v1/policy")
            results.check("GET /api/v1/policy → 200", status == 200)
            policy = json.loads(raw) if status == 200 else {}
            results.check(
                "policy projection non-empty",
                isinstance(policy, dict) and len(policy) > 0,
                f"n={len(policy) if isinstance(policy, dict) else 0}")

            # -- bool toggle -----------------------------------------------
            bool_key = "github.automerge"
            before = policy[bool_key]["value"]
            want = not before
            status, _, raw = _request(
                port, f"/api/v1/policy/{bool_key}",
                method="POST", body={"value": want},
                headers={**_csrf("bool"), "Tailscale-User-Login": "brian@github"})
            entry = json.loads(raw) if raw else {}
            results.check(
                "bool toggle POST",
                status == 200 and entry.get("value") is want,
                f"status={status} value={entry.get('value')!r} want={want!r}")
            results.check(
                "bool toggle modified + last_changed",
                entry.get("modified") is True
                and isinstance(entry.get("last_changed"), dict)
                and entry["last_changed"].get("actor") == "brian@github",
                str(entry.get("last_changed")))

            # -- int set ---------------------------------------------------
            int_key = "notify.digest_max_count"
            status, _, raw = _request(port, "/api/v1/policy")
            current = json.loads(raw)[int_key]["value"]
            new_int = 11 if current != 11 else 12
            status, _, raw = _request(
                port, f"/api/v1/policy/{int_key}",
                method="POST", body={"value": new_int},
                headers={**_csrf("int"), "Tailscale-User-Login": "brian@github"})
            entry = json.loads(raw) if raw else {}
            results.check(
                "int set POST",
                status == 200 and entry.get("value") == new_int,
                f"status={status} value={entry.get('value')!r}")

            # -- enum set --------------------------------------------------
            enum_key = "verify.scope"
            status, _, raw = _request(port, "/api/v1/policy")
            current = json.loads(raw)[enum_key]["value"]
            new_enum = "relevant" if current != "relevant" else "full"
            status, _, raw = _request(
                port, f"/api/v1/policy/{enum_key}",
                method="POST", body={"value": new_enum},
                headers={**_csrf("enum"), "Tailscale-User-Login": "brian@github"})
            entry = json.loads(raw) if raw else {}
            results.check(
                "enum set POST",
                status == 200 and entry.get("value") == new_enum,
                f"status={status} value={entry.get('value')!r}")

            # -- globs set -------------------------------------------------
            # scope.tool_pollution_ignore is an immutable containment floor;
            # exercise the editable globs control with guarded paths instead.
            globs_key = "workflow.guarded_paths"
            new_globs = ["agentos/web/*", "agentos/service.py", "docs/design/*"]
            status, _, raw = _request(
                port, f"/api/v1/policy/{globs_key}",
                method="POST", body={"value": new_globs},
                headers={**_csrf("globs"), "Tailscale-User-Login": "brian@github"})
            entry = json.loads(raw) if raw else {}
            results.check(
                "globs set POST",
                status == 200 and entry.get("value") == new_globs,
                f"status={status} value={entry.get('value')!r}")

            # -- float set (number control kind) ---------------------------
            float_key = "driver.poll_seconds"
            status, _, raw = _request(
                port, f"/api/v1/policy/{float_key}",
                method="POST", body={"value": 7.5},
                headers={**_csrf("float"), "Tailscale-User-Login": "brian@github"})
            entry = json.loads(raw) if raw else {}
            results.check(
                "float set POST",
                status == 200 and entry.get("value") == 7.5,
                f"status={status} value={entry.get('value')!r}")

            # -- safety-floor rejection ------------------------------------
            floor_key = "safety.kernel_sandbox"
            status, _, raw = _request(
                port, f"/api/v1/policy/{floor_key}",
                method="POST", body={"value": False},
                headers={**_csrf("floor"), "Tailscale-User-Login": "brian@github"})
            err = json.loads(raw) if raw else {}
            results.check(
                "safety-floor rejection",
                status == 403 and err.get("error") == ERR_SAFETY_FLOOR,
                f"status={status} error={err.get('error')!r}")
            status, _, raw = _request(port, "/api/v1/policy")
            still = json.loads(raw)[floor_key]["value"]
            results.check(
                "safety-floor value unchanged",
                still is True,
                f"value={still!r}")

            # -- unknown-key rejection -------------------------------------
            status, _, raw = _request(
                port, "/api/v1/policy/not.a.real.key",
                method="POST", body={"value": 1},
                headers={**_csrf("unk"), "Tailscale-User-Login": "brian@github"})
            err = json.loads(raw) if raw else {}
            results.check(
                "unknown-key rejection",
                status == 400 and err.get("error") == ERR_UNKNOWN_KEY,
                f"status={status} error={err.get('error')!r}")

            # -- CSRF required on mutations --------------------------------
            status, _, raw = _request(
                port, f"/api/v1/policy/{bool_key}",
                method="POST", body={"value": True},
                headers={"Content-Type": "application/json"})
            results.check(
                "POST without CSRF denied",
                status == 403 and b"csrf_required" in raw,
                f"status={status}")

            # -- confirmed values re-read ----------------------------------
            status, _, raw = _request(port, "/api/v1/policy")
            final = json.loads(raw) if status == 200 else {}
            results.check(
                "re-read reflects mutations",
                final.get(bool_key, {}).get("value") is want
                and final.get(int_key, {}).get("value") == new_int
                and final.get(enum_key, {}).get("value") == new_enum
                and final.get(globs_key, {}).get("value") == new_globs
                and final.get(float_key, {}).get("value") == 7.5)

            _browser_proof(port, results)

        finally:
            server.shutdown()
            server.server_close()
            reset_store()
            if prev_state is None:
                os.environ.pop("AGENTOS_STATE_ROOT", None)
            else:
                os.environ["AGENTOS_STATE_ROOT"] = prev_state
    except Exception as exc:  # noqa: BLE001 — proof runner surfaces everything
        print(f"FAIL  harness: {exc}")
        traceback.print_exc()
        return 1
    finally:
        resources.close()

    print()
    total = len(results.rows)
    failed = results.failed
    print(f"{total - failed}/{total} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
