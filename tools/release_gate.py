#!/usr/bin/env python3
"""Bounded focused checks; product smoke runs only outside mission containment.

The full suite remains available explicitly through tools/test_gate.py.
"""
from __future__ import annotations

import argparse
import importlib
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import re
import signal
import shutil
import subprocess
import sys
import tempfile
import time
import threading
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from agentos.release_checks import SMOKE_CHECKS, candidate_scope
from agentos.brain_gate import project_verdict, redact_diagnostics, release_failures
# Proofs that need local containment or the configured remote Mac.
from agentos.proof_stages import CONTAINED_VERIFICATION_CHECKS
from agentos.test_impact import RELEASE_WIDE_MODULES, disposable_command_proofs
from tools.test_gate import load_gate_registry
from tools import mac_gate, release_browser_proof
from agentos.runner import fly_gate

SMOKE_SECONDS = 300
# The end-to-end mission demo is the flaky smoke check ('FAILED' != 'MERGED'
# in 16 of 24 red smoke packs). It gets exactly one automatic retry, and the
# verdict reports it. Every smoke check runs alone, so a demo red never reds
# the approval-digest safety test or the CLI startup proof.
SMOKE_RETRY = frozenset({"test_release_mission"})
# One isolated worker item (a test module, its selected methods, or one
# disposable command proof). Unit modules finish in seconds; the budget is a
# wedge detector, not a target.
CHECK_SECONDS = 300
# Registered native rehearsals that drive the real candidate pipeline several
# times per run. Measured 2026-09-12 on the driver Mac: postgres_service_proof
# 274 s of work (candidate 193 s, success 44 s). They get one longer item
# budget instead of a shared deadline they can never fit. Measured 2026-10-08
# on the driver Mac: postgres_pipeline_choices_proof 237 s alone and 301 s in
# the shared pool, where the 300 s budget stopped candidate 598517ed.
EXTENDED_CHECK_SECONDS = 600
# Proofs whose fixture needs more local disk than a Fly gate Machine has
# (postgres_load_proof refuses below 20 GiB free: observed on Fly 2026-10-09).
# They stay deferred to the Mac deploy gate at landing.
LOCAL_DISK_CHECKS = frozenset({"tools/postgres_load_proof.py"})
EXTENDED_CHECKS = frozenset({"tools/postgres_service_proof.py", "tools/postgres_operator_rows_proof.py",
                             "tools/postgres_pipeline_choices_proof.py"})
# The large-history rehearsal already declares a 600-second fixture bound.
# Its legacy reference took 263 seconds under the shared pool; a prior serial
# complete run took 267 seconds. Preserve every assertion and isolate its load.
SERIAL_CHECKS = frozenset({"tools/postgres_operator_rows_proof.py"})
# The large-history rehearsal counts statements, not seconds. On the busy core
# it ran past 600 s (2026-11-23, release candidate 2b715c13: "required check
# interrupted") while taking about 115 s on the driver Mac.
LONG_CHECK_SECONDS = {"tools/postgres_operator_rows_proof.py": 1500}
POOL_WORKERS = 4
# Each finite wave admits at most four workers with their full item budgets.
# A large selected set gets additional bounded waves, never a silently
# unstarted tail because earlier, unrelated checks used a shared clock.
FOCUSED_SECONDS = 900


@contextmanager
def cancellation_signals():
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    def interrupted(signum, _frame):
        raise KeyboardInterrupt(f"release check cancelled by signal {signum}")
    previous = {sig: signal.signal(sig, interrupted) for sig in (signal.SIGINT, signal.SIGTERM)}
    try:
        yield
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def stop_worker(proc):
    # Do not interrupt the cleanup that lets the worker reap detached providers.
    previous = ({sig: signal.signal(sig, signal.SIG_IGN) for sig in (signal.SIGINT, signal.SIGTERM)}
                if threading.current_thread() is threading.main_thread() else {})
    try:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.wait()
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def reap_session(proc):
    """Kill what a finished check left in its own process group.

    Command proofs packed on one gate Machine run one after another; a proof's
    stray child (a server it did not stop) must not reach the next proof.
    """
    if type(getattr(proc, "pid", None)) is not int:
        return
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


class RequiredResult(unittest.TextTestResult):
    def addSkip(self, test, reason):
        self.addFailure(test, (AssertionError, AssertionError(
            f"required check skipped: {reason}"), None))


class RequiredRuntimeUnavailable(RuntimeError):
    pass


def postgres_binaries():
    """Use installed PG18 tools; never read a DSN or start a shared service."""
    binary = shutil.which("initdb")
    candidates = [Path("/opt/homebrew/opt/postgresql@18/bin"),
                  Path("/usr/local/opt/postgresql@18/bin"), Path("/usr/lib/postgresql/18/bin")]
    if binary:
        candidates.append(Path(binary).parent)
    for directory in candidates:
        if all((directory / name).is_file() for name in ("initdb", "pg_ctl", "pg_dump", "pg_restore")):
            version = subprocess.check_output([str(directory / "initdb"), "--version"], text=True)
            if "(PostgreSQL) 18." in version:
                return directory
    raise RequiredRuntimeUnavailable("Install PostgreSQL 18 binaries for disposable required proof")


class CommandProof(unittest.TestCase):
    def __init__(self, path):
        super().__init__()
        self.path = path

    def id(self):
        return self.path

    def __str__(self):
        # Unittest failure headers must name this proof for shard attribution.
        return self.path

    def runTest(self):
        if self.path not in disposable_command_proofs(ROOT):
            self.fail(f"unregistered required command proof: {self.path}")
        try:
            importlib.import_module("psycopg")
        except ImportError as exc:
            raise RequiredRuntimeUnavailable("Install this checkout's postgres Python extra") from exc
        binaries = postgres_binaries()
        module = importlib.import_module(self.path[:-3].replace("/", "."))
        # A proof names the optional extras it needs (pyproject.toml
        # [project.optional-dependencies]); a missing one is an infrastructure
        # gap with a remedy, never a product red.
        for name, extra in getattr(module, "REQUIRED_EXTRAS", ()):
            try:
                importlib.import_module(name)
            except ImportError as exc:
                raise RequiredRuntimeUnavailable(
                    f"Install this checkout's {extra} Python extra ({name})") from exc
        result = (module.prove(ROOT, binaries) if self.path == "tools/postgres_cli_startup_proof.py"
                  else module.prove(binaries))
        print(json.dumps(result, sort_keys=True), flush=True)


def cleanup_handles(handles):
    def clean(handle):
        errors = []
        try:
            if handle.paths.request.exists():
                if handle.outcome() is None:
                    handle.cancel(timeout_seconds=5)
                handle.wait(timeout_seconds=2)
        except Exception as exc:
            errors.append(f"{type(exc).__name__}: {exc}")
            # SIGINT enters the supervisor's exception cleanup, which owns
            # the detached provider. SIGKILL would strand that provider.
            try:
                os.kill(handle.supervisor_pid, signal.SIGINT)
                handle.wait(timeout_seconds=5)
            except Exception as cleanup_error:
                errors.append(f"{type(cleanup_error).__name__}: {cleanup_error}")
        return errors
    active = [handle for handle in handles if handle.paths.request.exists()]
    with ThreadPoolExecutor(max_workers=max(1, len(active))) as executor:
        return [error for errors in executor.map(clean, active) for error in errors]


# The load proof's own refusals when the host lacks disk for its fixture.
HEADROOM_REFUSALS = frozenset({"RuntimeError: fixture.insufficient_local_disk_headroom",
                               "RuntimeError: fixture.disk_headroom_exhausted"})


def headroom_refusal(detail) -> bool:
    lines = [line.strip() for line in str(detail).splitlines() if line.strip()]
    return bool(lines) and lines[-1] in HEADROOM_REFUSALS


def run_checks(checks: list[str], result_path=None) -> int:
    """A skipped or empty required check is missing proof, not green."""
    sys.path.insert(0, str(ROOT / "tests"))
    suite = unittest.TestSuite()
    for name in checks:
        suite.addTests([CommandProof(name)] if name.startswith("tools/") else
                       unittest.defaultTestLoader.loadTestsFromName("tests." + name))
    if suite.countTestCases() == 0:
        return 2
    # The smoke's supervisors detach from the worker process group. Keep
    # their real handles so interruption cancels providers before cleanup.
    from unittest.mock import patch
    from agentos.runner import process
    launch = process.launch
    handles = []
    def tracked_launch(*args, **kwargs):
        handle = launch(*args, **kwargs)
        handles.append(handle)
        return handle
    def interrupted(_signum, _frame):
        raise KeyboardInterrupt("required check interrupted")
    previous = signal.signal(signal.SIGTERM, interrupted)
    result = None
    def retain_result(*args, **kwargs):
        nonlocal result
        result = RequiredResult(*args, **kwargs)
        return result
    try:
        with patch.object(process, "launch", side_effect=tracked_launch):
            unittest.TextTestRunner(verbosity=2, resultclass=retain_result).run(suite)
    finally:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        cleanup_errors = cleanup_handles(handles)
        failures = ([{"test": test.id(), "detail": detail, "classification": (
                         "infrastructure" if "RequiredRuntimeUnavailable:" in detail
                         or headroom_refusal(detail) else "unknown")}
                     for test, detail in result.failures + result.errors] if result else [])
        if result_path:
            Path(result_path).write_text(json.dumps({
                "tests_run": result.testsRun if result else 0,
                "failures": failures, "cleanup_errors": cleanup_errors}))
        signal.signal(signal.SIGTERM, previous)
    return 0 if result and result.wasSuccessful() and not cleanup_errors else 1


def isolated_check(checks: list[str], seconds: float, stop=None, *, artifact_root=None, output=None) -> dict:
    started = time.monotonic()
    try:
        browser_proof = release_browser_proof.prepare(checks, ROOT, artifact_root)
    except release_browser_proof.BrowserProofUnavailable as exc:
        return {'checks': checks, 'exit_code': 75, 'incomplete': False, 'failed_modules': [],
                'wedged_modules': [], 'failures': [], 'classification': 'infrastructure',
                'infrastructure_blockers': [{'reason': str(exc), 'retryable': True,
                                             'required_host': 'qualified_native_browser'}]}
    with cancellation_signals(), tempfile.TemporaryDirectory(prefix="agentos-release-") as temporary:
        root = Path(temporary)
        # No ambient credentials, provider overrides, or production state.
        env = {key: os.environ[key] for key in ("PATH", "DEVELOPER_DIR", "SYSTEMROOT")
               if key in os.environ}
        env.update(HOME=str(root), TMPDIR=str(root), LC_ALL="C", LANG="C",
                   xcrun_db=str(root / "xcrun_db"), xcrun_nocache="1",
                   AGENTOS_STATE_ROOT=str(root / "state"),
                   AGENTOS_DISK_FLOOR_BYTES="0",
                   PYTHONDONTWRITEBYTECODE="1", PYTHONFAULTHANDLER="1",
                   PYTHONPATH=os.pathsep.join((
                       str(ROOT), str(ROOT / "tests"),
                       *(path for path in sys.path if path.endswith("site-packages")))))
        env.update(release_browser_proof.environment(browser_proof))
        report = root / "worker-result.json"
        proc = subprocess.Popen(
            [sys.executable, "-B", "-P", str(Path(__file__).resolve()),
             "--worker-result", str(report), "--worker", *checks],
            cwd=ROOT, env=env, start_new_session=True, stdout=output, stderr=output)
        timed_out = False
        try:
            while True:
                remaining = seconds - (time.monotonic() - started)
                if remaining <= 0 or (stop is not None and stop.is_set()):
                    raise subprocess.TimeoutExpired(proc.args, seconds)
                try:
                    code = proc.wait(timeout=min(remaining, .2))
                    break
                except subprocess.TimeoutExpired:
                    continue
        except subprocess.TimeoutExpired:
            timed_out = True
            code = 124
        finally:
            if timed_out or proc.poll() is None:
                stop_worker(proc)
            else:
                reap_session(proc)
        details = json.loads(report.read_text()) if report.is_file() else {}
        if browser_proof is not None:
            details['proof_artifacts'] = release_browser_proof.collect(browser_proof, exit_code=code)
            if code == 0 and not details['proof_artifacts']['complete']:
                code = 1
                details.setdefault('failures', []).append({'test': details['proof_artifacts']['check'],
                    'detail': details['proof_artifacts'].get('error', 'browser_proof_incomplete'),
                    'classification': 'unknown'})
        row = {"checks": checks, "exit_code": code, **details,
               "duration_seconds": round(time.monotonic() - started, 3),
               "classification": "infrastructure" if timed_out else ("passed" if code == 0 else "unknown"),
               "incomplete": timed_out}
        failures = details.get('failures') or []
        if (not timed_out and code != 0 and failures
                and all(headroom_refusal(failure.get('detail', '')) for failure in failures)):
            # The host refused the fixture for disk; that is not the Build's red.
            row['classification'] = 'infrastructure'
            row['infrastructure_blockers'] = [*(row.get('infrastructure_blockers') or []), {
                'reason': 'insufficient_disk_headroom', 'retryable': True,
                'free_bytes': int(shutil.disk_usage(root).free)}]
        return row


def budgeted_check(checks: list[str], seconds: int) -> dict:
    """One isolated item under exactly the budget its dispatch carried."""
    return {"budget_seconds": seconds, **isolated_check(checks, seconds)}


STORAGE_PROOF_PREFIXES = ("agentos/storage/", "tools/postgres_", "agentos/release_checks.py", "tools/release_gate.py")


def storage_touched(scope) -> bool:
    """Whether the candidate changes a path the Postgres proofs exist to prove.

    A scope without a recorded path list (older plans, fixtures) keeps every
    proof: unknown is never a reason to skip one.
    """
    paths = scope.get("paths") if isinstance(scope, dict) else None
    if not isinstance(paths, list):
        return True
    return any(str(name).startswith(STORAGE_PROOF_PREFIXES) for name in paths)


def remote_contained_selection(modules):
    """No configuration defers; a broken configuration still owes remote proof."""
    from agentos.runner import verify
    names = [name for name in modules if name in CONTAINED_VERIFICATION_CHECKS]
    if not names or verify._containment_provider()[1]:
        return [], None, None
    try:
        config = mac_gate.load_config(Path.home() / ".config/agentos/mac-gate.json")
    except (OSError, ValueError, TypeError, KeyError, mac_gate.MacGateError) as exc:
        return names, None, str(exc)
    return (names, config, None) if config is not None else ([], None, None)


def remote_contained_checks(names, config, error):
    """Use the bound Mac transport; unavailable infrastructure is never coverage."""
    if not names:
        return []
    from agentos.runner.fly_gate import LocalExecutionRequest
    rows = []
    try:
        if error:
            raise mac_gate.MacGateError(error)
        candidate = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
        with mac_gate.RemoteMac(config, ROOT, candidate).prepared() as remote:
            for shard, name in enumerate(names, 1):
                result = remote.execute_native_group(LocalExecutionRequest(shard, (name,), "contained_verification"))
                rows.append({"checks": [name], "source": "remote_macos", "exit_code": result.exit_code,
                             "incomplete": False, "timing": result.timing, "output": result.output,
                             "failures": [{"test": name, "detail": result.output}] if not result.passed else []})
    except (OSError, ValueError, TypeError, KeyError, mac_gate.MacGateError, subprocess.SubprocessError) as exc:
        rows.append({"checks": names, "source": "remote_macos", "exit_code": 75, "incomplete": False,
                     "failed_modules": [], "wedged_modules": [], "classification": "infrastructure",
                     "infrastructure_blockers": [{"reason": "mac_gate_unavailable", "checks": names,
                                                  "detail": str(exc), "retryable": True}]})
    return rows


def remaining_checks(modules, excluded):
    return [name for name in modules if name not in excluded]


def select_remote_checks(modules, args, contained):
    selection = ([], None, None)
    if not contained and not args.prelanding:
        selection = remote_contained_selection(modules)
    return selection, remaining_checks(modules, selection[0])


def remote_rows(rows):
    return [row for row in rows if row.get("source") == "remote_macos"]


def host_inapplicable_checks(modules):
    """Protected proofs this deploy-gate host cannot run by design, with reasons.

    The contained-verification proofs drive a real contained verification;
    a host with no local verification boundary (the hosted Linux core, which
    verifies missions in a Fly check cell: agentos/runner/fly_verify.py)
    answers ``verification containment unavailable`` to every one of them.
    Configured remote Macs run the contained proofs instead. Browser proofs
    still need a qualified macOS browser host. A deferral is never a pass.
    """
    from agentos.runner import verify
    reasons = {}
    remote, _config, _error = remote_contained_selection(modules)
    if not verify._containment_provider()[1]:
        reasons.update({name: "verification_containment_unavailable_on_host: this host has no local "
                        "verification boundary (agentos/runner/verify.py _containment_provider) and "
                        "the proof drives a real contained verification"
                        for name in modules if name in CONTAINED_VERIFICATION_CHECKS and name not in remote})
    if sys.platform != "darwin":
        reasons.update({name: "qualified_native_browser_host_required: browser proofs run only on a "
                        "qualified macOS browser host" for name in modules if name in release_browser_proof.CHECKS})
    return reasons


def item_budget(checks):
    base = EXTENDED_CHECK_SECONDS if any(name in EXTENDED_CHECKS for name in checks) else CHECK_SECONDS
    return max([base, *(LONG_CHECK_SECONDS.get(name, 0) for name in checks)])


def check_waves(scheduled, groups):
    waves, pending = [], []
    for name in scheduled:
        if any(check in SERIAL_CHECKS for check in groups[name]):
            if pending:
                waves.append(pending)
                pending = []
            waves.append([name])
        else:
            pending.append(name)
            if len(pending) == POOL_WORKERS:
                waves.append(pending)
                pending = []
    return [*waves, *([pending] if pending else [])]


def focused_checks(modules, stop=None, *, artifact_root=None):
    """Schedule the complete finite selection in bounded waves.

    Each item retains its own timeout. A wave has a fresh FOCUSED_SECONDS
    admission ceiling, so queue wait in prior waves cannot consume a check's
    runtime. Cancellation remains a recorded incomplete result.
    """
    modules, _routes = release_browser_proof.qualified_selection(modules)
    stop = threading.Event() if stop is None else stop
    groups = {}
    for name in modules:
        groups.setdefault(name.split(".")[0], []).append(name)
    groups = {module: [name for name in checks if not any(
        name.startswith(parent + ".") for parent in checks if parent != name)]
        for module, checks in groups.items()}
    # Long poles first, then the calibrated lane ordering: expensive modules
    # belong near the front, rather than starting a long proof at the end.
    lanes = load_gate_registry(ROOT / "tests/gate_manifest.json").canonical_lanes
    order = {name: (position, lane) for lane, names in enumerate(lanes)
             for position, name in enumerate(names)}
    scheduled = sorted(groups, key=lambda name: (
        0 if any(check in SERIAL_CHECKS for check in groups[name]) else
        1 if item_budget(groups[name]) > CHECK_SECONDS else 2, order.get(name, (10000, 0))))
    waves = check_waves(scheduled, groups)
    def run(checks, ceiling, wave):
        budget = item_budget(checks)
        remaining = ceiling - time.monotonic()
        if remaining < budget or stop.is_set():
            return {"checks": checks, "exit_code": 124, "incomplete": True,
                    "classification": "infrastructure", "budget_seconds": budget,
                    "wave": wave, "detail": ("not started: gate cancelled" if stop.is_set() else
                        f"not started: {max(0, round(remaining))} s remained in the "
                        f"{FOCUSED_SECONDS} s wave, {budget} s needed")}
        return {"budget_seconds": budget, "wave": wave, "waves": len(waves),
                **isolated_check(checks, budget, stop,
            **release_browser_proof.options(checks, artifact_root))}
    with cancellation_signals():
        executor = ThreadPoolExecutor(max_workers=POOL_WORKERS)
        try:
            results = []
            for wave, names in enumerate(waves, 1):
                # A serial check runs alone in its own wave, so that wave
                # admits at least the check's own budget.
                alone = len(names) == 1 and any(check in SERIAL_CHECKS for check in groups[names[0]])
                ceiling = time.monotonic() + (max(FOCUSED_SECONDS, item_budget(groups[names[0]]) + 5)
                                              if alone else FOCUSED_SECONDS)
                futures = [executor.submit(run, groups[name], ceiling, wave) for name in names]
                results.extend(future.result() for future in futures)
            return results
        finally:
            stop.set()
            executor.shutdown(wait=True, cancel_futures=True)


def partition_checks(modules):
    modules, _routes = release_browser_proof.qualified_selection(modules)
    registered = {name for lane in load_gate_registry(ROOT / "tests/gate_manifest.json").canonical_lanes
                  for name in lane}
    whole = sorted({name for name in modules
                    if "." not in name and not name.startswith("tools/") and name in registered})
    return whole, [name for name in modules if name not in whole
                   and not (name.split(".")[0] in whole and "." in name)]


def sharded_checks(modules, fly_options=()):
    """Run whole registered test modules through the sharded gate.

    Whole modules go to tools/test_gate.py --gate-module: ten calibrated
    shards, the wedge watchdog, and no wall-clock deadline, exactly as the
    full gate ran them. Measured 2026-09-12: test_service_loop alone takes
    361 s, so a whole integration module can never fit a 300 s pool item,
    and a wide change (a docs move touching 100 modules) cannot fit the
    pool's ceiling at all. Method-level checks, unregistered modules, and
    command proofs stay in the four-worker pool with per-item budgets.
    Returns (rows, remaining) where rows is empty when nothing shards.
    """
    whole, remaining = partition_checks(modules)
    if not whole:
        return [], remaining
    return shard_checks(whole, fly_options), remaining


#: Set by --skip-macos: a merge gate for a change that is not Apple-native
#: skips its Mac groups (agentos/proof_stages.apple_native); they stay owed.
SKIP_MACOS = False


def shard_checks(whole, fly_options, *, release=False, require_fly=False):
    """Retain the shard verdict before its disposable evidence is removed."""
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="agentos-sharded-") as temporary:
        verdict_path = Path(temporary) / "verdict.json"
        # Fly options come from the deploy driver for wide selections; the
        # token travels only in the inherited environment, never in argv.
        argv = [sys.executable, "-B", "-P", str(ROOT / "tools" / "test_gate.py"),
                *(flag for name in whole for flag in
                  ("--release-check" if release else "--gate-module", name)),
                "--verdict-path", str(verdict_path), *fly_options,
                *(["--fly-required"] if require_fly else []),
                *(["--skip-macos"] if SKIP_MACOS else [])]
        with cancellation_signals():
            completed = subprocess.run(argv, cwd=ROOT)
        try:
            verdict = json.loads(verdict_path.read_text())
        except (OSError, ValueError):
            verdict = {}
        # Resolve digest-bound child sidecars before the temporary directory
        # disappears. Missing details remain explicitly incomplete.
        diagnosis = project_verdict(verdict, evidence_root=Path(temporary)) or {}
    wedged = list(verdict.get("wedged_modules") or [])
    failed = list(verdict.get("failed_modules") or [])
    blockers = list(verdict.get("infrastructure_blockers") or [])
    advisory = {name for row in verdict.get("macos_advisory") or [] for name in row.get("modules") or []}
    code = completed.returncode
    if (release or require_fly) and code == 0 and (verdict.get("passed") is not True
            or verdict.get("complete") is not True or failed or wedged or blockers):
        code = 75
        blockers.append({"reason": "native_shard_verdict_unconfirmed", "retryable": True})
    if completed.returncode != 0 and not failed and not wedged and not blockers:
        failed = whole  # the sharded gate rejected the request before running
    module_results = []
    for name in whole:
        proved = (verdict.get("complete") is True and not blockers and not wedged
                  and name not in advisory and (code == 0 or bool(failed) and name not in failed))
        module_results.append({"check": name, "passed": proved,
                               "exit_code": 0 if proved else code})
    return [{"checks": whole, "exit_code": code,
             "module_results": module_results,
             "runner": "tools/test_gate.py", "budget_seconds": item_budget(whole) if release else None,
             "duration_seconds": round(time.monotonic() - started, 3),
             "incomplete": bool(wedged),
             "classification": ("passed" if code == 0
                                else "infrastructure" if wedged or blockers else "unknown"),
             "failed_modules": failed, "wedged_modules": wedged,
             "infrastructure_blockers": blockers, "macos_advisory": sorted(advisory),
             "fly_reconciliation_complete": verdict.get("fly_reconciliation_complete") is True,
             "failing_tests": list(verdict.get("failing_tests") or []),
             "failures": redact_diagnostics(diagnosis.get("failures", [])),
             "failure_evidence_complete": diagnosis.get("complete", False),
             "child_verdict_digest": diagnosis.get("digest"),
             "child_diagnostics_sha256": diagnosis.get("diagnostics_sha256"),
             "shard_status": list(verdict.get("shard_status") or [])}]


def fly_command_proofs(names):
    """The registered command proofs among ``names`` a Fly gate Machine may host.

    Contained proofs need a verification boundary (or the bound Mac), browser
    proofs a qualified browser host, the load proof more disk than a Machine
    has, and the CLI startup proof runs with the deploy smoke.
    """
    registered = set(disposable_command_proofs(ROOT))
    excluded = {*CONTAINED_VERIFICATION_CHECKS, *LOCAL_DISK_CHECKS, *release_browser_proof.CHECKS, *SMOKE_CHECKS}
    return [name for name in names if name in registered and name not in excluded]


# Fly failures that left no proof running: no Machine was ever dispatched,
# or the one created never ran past boot and reached its terminal cleanup.
FLY_UNAVAILABLE_STAGES = frozenset({"create", "boot"})


def fly_unavailable_reason(blockers):
    """Why Fly never held this proof, or None when its work may be unresolved."""
    if blockers and all(item.get("reason") == "fly_configuration_invalid" or (
            item.get("reason") == "fly_shard_unavailable" and item.get("machine_id")
            and item.get("stage") in FLY_UNAVAILABLE_STAGES and item.get("retryable") is True)
            for item in blockers):
        return "; ".join(dict.fromkeys(
            f"{item['reason']}: {item.get('detail') or item.get('stage')}" for item in blockers))
    return None


def fly_proof_checks(names, fly_options, *, artifact_root=None):
    """Run the command proofs on Fly gate Machines; one row per proof.

    The Machine keeps the proof's item budget, and the proof's structured
    worker result (exit status, failures, diagnostics) returns in its shard
    report. A Machine that ran without a valid result is unresolved work: the
    row blocks and is never replayed. Fallback stays the caller's choice.
    Under ``artifact_root`` the shard outputs the rows name outlive the run.
    """
    if not names:
        return []
    started = time.monotonic()
    fly_options = [flag for flag in fly_options if flag != "--fly-allow-local-fallback"]
    if artifact_root is not None:
        Path(artifact_root).mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="agentos-proofs-") as temporary:
        directory = tempfile.mkdtemp(prefix="fly-proofs-", dir=artifact_root) if artifact_root else temporary
        verdict_path = Path(directory) / "verdict.json"
        argv = [sys.executable, "-B", "-P", str(ROOT / "tools" / "test_gate.py"),
                *(flag for name in names for flag in ("--release-check", name)),
                "--verdict-path", str(verdict_path), *fly_options]
        with cancellation_signals():
            completed = subprocess.run(argv, cwd=ROOT)
        try:
            verdict = json.loads(verdict_path.read_text())
        except (OSError, ValueError):
            verdict = {}
        verdict = verdict if isinstance(verdict, dict) else {}
        statuses = verdict.get("shard_status") or []
        try:
            # Inline overflow moves complete proof details to the sidecar.
            if verdict.get("diagnostics_artifact"):
                statuses = json.loads(Path(verdict["diagnostics_artifact"]).read_text())["shard_status"]
        except (OSError, ValueError, TypeError, KeyError):
            pass
    blockers = [item for item in verdict.get("infrastructure_blockers") or [] if isinstance(item, dict)]
    # Several proofs may share one Machine: each proof's shard is the one
    # whose modules name it, and that shard's blockers belong to all of them.
    status = {name: item for item in statuses if isinstance(item, dict)
              for name in item.get("modules") or () if name in names}
    shards = {}
    for name, item in status.items():
        shards.setdefault(item.get("shard"), set()).add(name)
    def owners(item):
        modules = {name for name in item.get("modules") or () if name in names}
        return modules or (shards.get(item.get("shard"), set()) if item.get("shard") else set())
    shared = [item for item in blockers if not owners(item)]
    if not verdict:
        shared.append({"reason": "fly_proof_verdict_missing", "exit_code": completed.returncode,
                       "retryable": True})
    rows = []
    for name in names:
        own = [item for item in blockers if name in owners(item)]
        found = status.get(name, {})
        result = next((proof for proof in found.get("proofs") or []
                       if isinstance(proof, dict) and proof.get("checks") == [name]), None)
        row = {"checks": [name], "placement": "fly", "runner": "tools/test_gate.py",
               "budget_seconds": item_budget([name]),
               "duration_seconds": round(time.monotonic() - started, 3),
               "fly_reconciliation_complete": verdict.get("fly_reconciliation_complete") is True,
               "shard_status": [found] if found else [], "output_artifact": found.get("output_artifact")}
        if result is not None:
            # The remote result stands as reported, red included; Machine
            # blockers add to it and keep a green result from passing.
            row.update({key: result[key] for key in (
                "exit_code", "budget_seconds", "duration_seconds", "classification", "incomplete",
                "tests_run", "failures", "omitted_failures", "cleanup_errors", "detail") if key in result})
            row["infrastructure_blockers"] = [*result.get("infrastructure_blockers", []), *own, *shared]
            if (own or shared) and row["exit_code"] == 0:
                row.update(exit_code=75, classification="infrastructure",
                           failed_modules=[], wedged_modules=[])
        else:
            row.update(exit_code=75, classification="infrastructure", incomplete=False,
                       failures=[], failed_modules=[], wedged_modules=[],
                       infrastructure_blockers=[*own, *shared] or [
                           {"reason": "fly_proof_result_missing", "retryable": True}])
            reason = fly_unavailable_reason(row["infrastructure_blockers"])
            row.update({"fly_unavailable": reason} if reason else {"fly_unresolved": True})
        rows.append(row)
    return rows


def proof_fallback(rows, fly_options, *, artifact_root=None, pending=()):
    """Fly proof rows kept, and the local pool's rows with any explicit fallback.

    Only ``--fly-allow-local-fallback`` sends a proof Fly never held to the
    existing local pool, recording the reason and the Fly attempt. A remote
    red or unresolved Machine is never replaced or replayed. ``pending``
    names the local pool's own checks, run in the same pool.
    """
    fallback = ({row["checks"][0]: row for row in rows if row.get("fly_unavailable")}
                if "--fly-allow-local-fallback" in fly_options else {})
    local = (focused_checks([*pending, *fallback],
                            **release_browser_proof.options([*pending, *fallback], artifact_root))
             if pending or fallback else [])
    for row in local:
        attempts = [fallback[name] for name in row["checks"] if name in fallback]
        if attempts:
            print("Fly unavailable; local pool runs " + ", ".join(row["checks"]) + ": "
                  + "; ".join(attempt["fly_unavailable"] for attempt in attempts), flush=True)
            row.update(placement="local_pool", fly_fallback=[
                {"check": attempt["checks"][0], "reason": attempt["fly_unavailable"],
                 "fly_attempt": attempt} for attempt in attempts])
    return [row for row in rows if row["checks"][0] not in fallback], local


# Gate passes that share only the Fly app run at the same time. Measured on
# landing abc61a39 (2026-11-26): the whole-module pass took 29 minutes and the
# proof pass, waiting behind it, 14 more. Each pass is its own test_gate child
# with its own Machines, so running them together changes no verdict, only the
# wall clock. AGENTOS_GATE_SEQUENTIAL=1 restores one pass after another.
SEQUENTIAL_VAR = "AGENTOS_GATE_SEQUENTIAL"


def stop_children():
    """Kill this gate's child processes, as subprocess.run kills its own child."""
    try:
        listed = subprocess.run(["pgrep", "-P", str(os.getpid())],
                                capture_output=True, text=True, check=False).stdout
    except OSError:
        return
    for pid in listed.split():
        try:
            os.kill(int(pid), signal.SIGKILL)
        except (ProcessLookupError, ValueError):
            pass


def concurrently(*calls):
    """Run zero-argument calls at the same time; return results in call order.

    An exception or cancellation in any call stops every pass's children,
    as a sequential run would never have started the later passes.
    """
    if len(calls) < 2 or os.environ.get(SEQUENTIAL_VAR) == "1":
        return [call() for call in calls]
    with cancellation_signals():
        executor = ThreadPoolExecutor(max_workers=len(calls), thread_name_prefix="release-gate-pass")
        futures = [executor.submit(call) for call in calls]
        try:
            return [future.result() for future in futures]
        except BaseException:
            stop_children()
            raise
        finally:
            executor.shutdown(wait=True, cancel_futures=True)


def native_shard_checks(modules, fly_options, *, artifact_root=None):
    """Keep whole modules unbounded; each command proof gets its own Machine;
    batch the other bounded checks except serial ones. The serial checks
    run one after another, alongside the other passes."""
    fly_options = [flag for flag in fly_options if flag != "--fly-allow-local-fallback"]
    whole, bounded = partition_checks(modules)
    proofs = fly_command_proofs(bounded)
    bounded = [name for name in bounded if name not in proofs]
    serial = [name for name in bounded if name in SERIAL_CHECKS]
    bounded = [name for name in bounded if name not in SERIAL_CHECKS]
    passes = []
    if whole:
        passes.append(lambda: shard_checks(whole, fly_options, require_fly=True))
    if proofs:
        passes.append(lambda: fly_proof_checks(proofs, fly_options, artifact_root=artifact_root))
    if bounded:
        passes.append(lambda: shard_checks(bounded, fly_options, release=True))
    if serial:
        passes.append(lambda: [row for name in serial
                               for row in shard_checks([name], fly_options, release=True)])
    return [row for rows in concurrently(*passes) for row in rows]


def release_checks(modules, fly_options=(), *, artifact_root=None):
    """Overlap local proof workers with offloaded shards; retain every verdict.

    With Fly options, each eligible command proof runs on its own gate
    Machine instead of the core's local pool.
    """
    proofs = fly_command_proofs(partition_checks(modules)[1]) if fly_options else []
    modules = [name for name in modules if name not in proofs]
    whole, remaining = partition_checks(modules) if fly_options else ([], [])
    if not (fly_options and (whole or proofs) and remaining):
        sharded, remaining = sharded_checks(modules, fly_options)
        offloaded, local = proof_fallback(fly_proof_checks(proofs, fly_options, artifact_root=artifact_root),
                                          fly_options, artifact_root=artifact_root, pending=remaining)
        return [*sharded, *offloaded, *local], False
    stop = threading.Event()
    with cancellation_signals():
        executor = ThreadPoolExecutor(max_workers=1)
        pending = executor.submit(focused_checks, remaining, stop,
            **release_browser_proof.options(remaining, artifact_root))
        try:
            sharded, _ = sharded_checks(modules, fly_options)
            offloaded = fly_proof_checks(proofs, fly_options, artifact_root=artifact_root)
            local = pending.result()
            # Any explicit fallback waits for the shared pool, keeping its bound.
            offloaded, fallen = proof_fallback(offloaded, fly_options, artifact_root=artifact_root)
            return [*sharded, *offloaded, *local, *fallen], True
        finally:
            stop.set()
            executor.shutdown(wait=True, cancel_futures=True)


# A red with at most this many failed checks earns one serial rerun of just
# those checks (owner ruling 2026-09-25). Broader reds block immediately.
RERUN_LIMIT = 5
# The rerun can turn the verdict green only when every first-attempt red was
# an explicit latency deadline a proof enforces on itself, such as the board
# proof's 'bounded board proof exceeded its deadline' that a loaded gate host
# raises (tests/test_operator_board_latency.py). That pass is recorded as
# flaky_under_load. Any other red stays red even when its rerun passes.
LATENCY_DEADLINE = re.compile(r"(?:[\w.]+\.)?TimeoutError: (?:.+ )?exceeded its deadline")


def latency_deadline(detail) -> bool:
    """Whether a failure's raised exception is an explicit latency deadline."""
    lines = [line.strip() for line in str(detail or "").splitlines() if line.strip()]
    return bool(lines) and LATENCY_DEADLINE.fullmatch(lines[-1]) is not None


def latency_only(row) -> bool:
    """A complete test red whose every recorded failure is a latency deadline.

    A wedge, a timeout, a blocker, a cleanup error, or omitted or incomplete
    evidence is never a latency deadline."""
    failures = row.get("failures") or []
    return (row["exit_code"] == 1 and row.get("incomplete") is not True
            and not row.get("wedged_modules") and not row.get("infrastructure_blockers")
            and not row.get("cleanup_errors") and not row.get("omitted_failures")
            and row.get("failure_evidence_complete", True) is True and bool(failures)
            and all(isinstance(failure, dict) and latency_deadline(
                failure.get("evidence") or failure.get("detail")) for failure in failures))


def rerun_green(name, rows) -> bool:
    return any(name in (row.get("checks") or []) and row["exit_code"] == 0
               and row.get("incomplete") is not True and not row.get("infrastructure_blockers")
               for row in rows)


def flaky_under_load(names, first_rows, rerun_rows):
    """Both attempts of each recovered proof, with one attention line each."""
    notes = []
    for name in names:
        print(f"ATTENTION flaky_under_load: {name} exceeded its latency deadline, "
              "then passed its single rerun", flush=True)
        notes.append({"check": name, "note": "flaky_under_load", "attempts": [
            {"attempt": label, **row} for label, rows in (("initial", first_rows), ("rerun", rerun_rows))
            for row in rows if name in (row.get("checks") or [])]})
    return notes


def smoke_checks():
    """Run each smoke check as its own blocking row; retry the demo once."""
    rows = []
    for name in SMOKE_CHECKS:
        row = isolated_check([name], SMOKE_SECONDS)
        if row["exit_code"] != 0 and name in SMOKE_RETRY:
            print(f"Retrying {name} once (exit {row['exit_code']})", flush=True)
            second = isolated_check([name], SMOKE_SECONDS)
            # An unobserved retry cannot erase the first red.
            row = ({**row, "retry": {"attempt": second, "rescued": False}}
                   if second.get("infrastructure_blockers") else
                   {**second, "retry": {"first_attempt": row, "rescued": second["exit_code"] == 0}})
        rows.append(row)
    return rows


def rerun_failed(names, fly_options=(), *, artifact_root=None, fly_proofs=()):
    """Rerun each failed check once, alone, so load from the first pass
    cannot repeat. The verdict passes only if every rerun passes and every
    first red was an explicit latency deadline (latency_only). A proof
    that ran on Fly reruns there without local fallback: a core result never
    replaces its remote red."""
    names, _routes = release_browser_proof.qualified_selection(names)
    whole, _ = partition_checks(names)
    rows = []
    for name in names:
        if name in whole:
            rows.extend(sharded_checks([name], fly_options)[0])
        elif name in fly_proofs:
            rows.extend(fly_proof_checks([name], fly_options, artifact_root=artifact_root))
        else:
            rows.append({"budget_seconds": item_budget([name]),
                         **isolated_check([name], item_budget([name]),
                             **release_browser_proof.options([name], artifact_root))})
    return rows


def prelanding_checks(modules) -> int:
    """Fail fast before an operator landing: run the local pool's proofs
    (browser proofs and any other tools/ proof the landing runs locally)
    one at a time with the landing's own runner, and stop at the first
    failure. It writes no verdict and no receipt; it is never coverage."""
    local = [name for name in partition_checks(modules)[1] if name.startswith("tools/")]
    if not local:
        print("pre-landing: no local real-environment proof selected; skipping", flush=True)
        return 0
    artifact_root = Path(tempfile.mkdtemp(prefix="agentos-prelanding-"))
    for position, name in enumerate(local, 1):
        print(f"pre-landing {position}/{len(local)}: {name}", flush=True)
        row = isolated_check([name], item_budget([name]),
                             **release_browser_proof.options([name], artifact_root))
        if row["exit_code"] != 0:
            print(f"PRE-LANDING FAILED: {name} exit {row['exit_code']} ({row.get('classification')}); "
                  f"artifacts kept in {artifact_root}", flush=True)
            print(json.dumps(redact_diagnostics({key: row[key] for key in (
                "failures", "infrastructure_blockers", "proof_artifacts") if key in row}),
                sort_keys=True, default=str), flush=True)
            return 2
        print(f"pre-landing passed: {name}", flush=True)
    shutil.rmtree(artifact_root, ignore_errors=True)
    return 0


RELEASE_PLAN_SCHEMA = "agentos.release-plan.v1"


def release_plan(base: str, head: str | None = None) -> dict:
    """The release-proof plan judged by THIS checkout's own declarations.

    The deploy driver runs it inside the prepared candidate worktree, so a
    candidate that adds a declaration for a new file is judged by that
    declaration and not by the declarations of the build the driver runs
    (the 2026-10-12 rate_card.json and iOS fixture blocks). The scope's
    kind is the verdict: a blocked plan is printed, never raised. ``head``
    plans another commit than HEAD (the merge gate plans main's own move).
    """
    checkout = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    head = head or checkout
    scope = candidate_scope(ROOT, base, head)
    if scope["kind"] == "focused":
        # Proofs this host cannot run by design leave the plan (recorded with
        # their reasons) instead of appearing as deferred in every release.
        not_applicable = host_inapplicable_checks(scope["modules"])
        remaining = [name for name in scope["modules"] if name not in not_applicable]
        if not_applicable and remaining:
            scope = {**scope, "modules": remaining, "host_inapplicable": not_applicable}
    return {"schema": RELEASE_PLAN_SCHEMA, "commit": head, "declarations_commit": checkout,
            "base_commit": base, "scope": scope}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--focused", action="store_true", help="contained composition: defer process smoke to deploy")
    parser.add_argument("--defer-native", action="store_true", help="retain native deferral for one comparison landing")
    parser.add_argument("--prelanding", action="store_true",
                        help="fail fast before landing: focused selection, local proofs only, no verdict")
    parser.add_argument("--base")
    parser.add_argument("--head", help="with --plan: the commit to plan instead of HEAD")
    parser.add_argument("--plan", action="store_true",
                        help="print this checkout's release plan for --base as JSON and exit; runs nothing")
    parser.add_argument("--gate-module", action="append", default=[])
    parser.add_argument("--verdict-path", type=Path)
    parser.add_argument("--worker", nargs="+")
    parser.add_argument("--worker-result", type=Path)
    # Every Fly flag the deploy driver (agentos/deploy.py _prepare_fly_gate)
    # emits must be declared here: this script is the driver's gate command
    # and forwards the flags to tools/test_gate.py for the sharded run. All
    # are optional, so an older caller that passes none still works.
    for flag in ("--fly-candidate", "--fly-image", "--fly-app", "--fly-region",
                 "--fly-pool-size", "--fly-sweep-stale-hours", "--fly-hold-path"):
        parser.add_argument(flag, help="forwarded to the sharded gate for wide selections")
    parser.add_argument("--fly-allow-local-fallback", action="store_true")
    parser.add_argument("--skip-macos", action="store_true",
                        help="merge gate for a change that is not Apple-native: skip Mac groups, record them owed")
    args = parser.parse_args(argv)
    global SKIP_MACOS
    SKIP_MACOS = args.skip_macos
    args.focused = args.focused or args.prelanding
    artifact_root = args.verdict_path.with_suffix('.artifacts') if args.verdict_path else None
    fly_options = [item for flag, value in (
        ("--fly-candidate", args.fly_candidate), ("--fly-image", args.fly_image),
        ("--fly-app", args.fly_app), ("--fly-region", args.fly_region),
        ("--fly-pool-size", args.fly_pool_size),
        ("--fly-sweep-stale-hours", args.fly_sweep_stale_hours),
        ("--fly-hold-path", args.fly_hold_path)) if value
        for item in (flag, value)]
    if args.fly_allow_local_fallback:
        fly_options.append("--fly-allow-local-fallback")
    if args.worker:
        return run_checks(args.worker, args.worker_result)
    if args.plan:
        if not args.base:
            parser.error("--plan requires --base")
        print(json.dumps(release_plan(args.base, args.head), sort_keys=True), flush=True)
        return 0
    modules = args.gate_module
    if not modules:
        # Canonical composition proof: authored mission commands carry the
        # affected behavior; the deploy driver supplies the complete selection.
        modules = [*RELEASE_WIDE_MODULES, "test_product_smoke.AssetClosureTest"]
    scope = None
    if args.base:
        head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
        scope = candidate_scope(ROOT, args.base, head)
        if scope["kind"] != "blocked":
            modules = list(dict.fromkeys([*scope["modules"], *args.gate_module]))
    modules, qualified_routes = release_browser_proof.qualified_selection(modules)
    results, overlapping, smoke = [], False, []
    contained = os.environ.get("AGENTOS_VERIFICATION_CONTAINED") == "1"
    # The verdict names exactly which checks this run executed and which it
    # deferred to deploy context, so a landing receipt can be bound to them.
    deferred, executed, native = [], [], []
    not_applicable = {}
    required = list(dict.fromkeys(modules))
    remote = ([], None, None)
    skipped_mac = []
    if scope is None or scope["kind"] != "blocked":
        remote, modules = select_remote_checks(modules, args, contained)
        if SKIP_MACOS and remote[0]:
            # Contained proofs bound for the remote Mac stay owed, not run here.
            skipped_mac, remote = list(remote[0]), ([], None, None)
        if args.focused:
            from agentos.verification_preflight import landing_hazard_modules
            hazards = landing_hazard_modules(str(ROOT))
            deferred = [name for name in modules if name == "tools/postgres_cli_startup_proof.py"
                        or name in CONTAINED_VERIFICATION_CHECKS or name in LOCAL_DISK_CHECKS]
            native = [name for name in modules if name not in deferred
                if (name.startswith("tools/") or name.split(".")[0] in hazards)
                and (contained or name not in release_browser_proof.CHECKS)]
            # Owner ruling 2026-10-13: the Postgres proofs are the release
            # gate's job; a landing runs them only when the change touches
            # what they prove (agentos/storage or a proof itself).
            if not storage_touched(scope):
                moved = [name for name in native if name.startswith("tools/postgres_")]
                deferred, native = [*deferred, *moved], [name for name in native if name not in moved]
            if args.defer_native or contained:
                deferred, native = [*deferred, *native], []
            if deferred:
                print("Required deploy-context checks: " + ", ".join(deferred), flush=True)
            modules = [name for name in modules if name not in deferred and name not in native]
            if args.prelanding:
                return prelanding_checks(modules)
        else:
            not_applicable = host_inapplicable_checks(modules)
            if not_applicable:
                deferred.extend(not_applicable)
                modules = [name for name in modules if name not in not_applicable]
                print("Not applicable on this host: " + "; ".join(
                    f"{name} ({reason})" for name, reason in not_applicable.items()), flush=True)
            smoke = smoke_checks()
            results.extend(smoke)
            executed.extend(SMOKE_CHECKS)
            # Avoid repeating a whole module already covered by the smoke.
            modules = [name for name in modules if not any(
                name == done or name.startswith(done + ".") for done in SMOKE_CHECKS)]
        if all(row["exit_code"] == 0 for row in results):
            executed.extend(modules)

            def native_pass():
                return native_shard_checks(native, fly_options, artifact_root=artifact_root) if native else []

            def other_pass():
                if not args.focused or not contained:
                    # A red sharded run still runs the pool: a complete red list
                    # beats a truncated one (the 2026-08-06 wedge lesson).
                    # Operator landing is outside the verification cell. Whole
                    # modules there use the same sharded runner as deployment.
                    return release_checks(modules, fly_options, artifact_root=artifact_root)
                return focused_checks(modules, **release_browser_proof.options(modules, artifact_root)), False

            native_results, (checked, overlapping) = concurrently(native_pass, other_pass)
            if native:
                for row in native_results:
                    # Fly that never held a proof defers it; a Machine that ran
                    # without a valid result is unresolved and blocks instead.
                    if (row["exit_code"] == 75 and not row.get("failed_modules")
                            and not row.get("wedged_modules") and not row.get("fly_unresolved")):
                        deferred.extend(row["checks"])
                        row["deferred"] = True
                executed.extend(name for name in native if name not in deferred)
                results.extend(native_results)
            results.extend(checked)
            results.extend(remote_contained_checks(*remote))
            executed.extend(remote[0])
    # Owner ruling 2026-11-16: a red or unreachable Mac result blocks nothing
    # and proves nothing. It stays visible and is owed like a deferral.
    for row in results:
        if (row.get("source") == "remote_macos" and row["exit_code"] != 0
                and fly_gate.MACOS_RESULTS_ADVISORY):
            row.update(deferred=True, macos_advisory=list(row["checks"]))
    advisory = list(dict.fromkeys([*skipped_mac,
                                   *(name for row in results for name in row.get("macos_advisory") or [])]))
    deferred.extend(name for name in advisory if name not in deferred)
    executed = [name for name in executed if name not in advisory]
    if advisory:
        print("macOS advisory (does not block): " + ", ".join(advisory), flush=True)
    observed = [row for row in results if not row.get("deferred")]
    passed = bool(results) and all(row["exit_code"] == 0 for row in observed)
    def names(row, key):
        if key in row:
            return list(row[key])
        flag = row["exit_code"] if key == "failed_modules" else row["incomplete"]
        return list(row["checks"]) if flag else []
    def outcome(rows):
        failures = [failure for row in rows for failure in
                    release_failures(row["checks"], row.get("failures", []))]
        return {"failed_modules": [name for row in rows for name in names(row, "failed_modules")],
                "wedged_modules": [name for row in rows for name in names(row, "wedged_modules")],
                "failing_tests": [failure["test"] for row in rows for failure in row.get("failures", [])]
                                 + [name for row in rows for name in row.get("failing_tests", [])],
                "failures": failures,
                "failure_evidence_complete": all(row.get("failure_evidence_complete", True)
                    for row in rows if row["exit_code"] != 0)}
    first = outcome(observed)
    blockers = [item for row in observed for item in row.get("infrastructure_blockers", [])]
    final, rerun, flaky = first, None, []
    failed = remaining_checks(dict.fromkeys(first["failed_modules"] + first["wedged_modules"]), remote[0])
    # The smoke gates every other check; if any of it failed, nothing else ran.
    smoke_ran = args.focused or bool(smoke) and all(row["exit_code"] == 0 for row in smoke)
    if (not passed and smoke_ran and 0 < len(failed) <= RERUN_LIMIT
            and not blockers
            and os.environ.get("AGENTOS_VERIFICATION_CONTAINED") != "1"):
        print("Rerunning failed checks once, one at a time: " + ", ".join(failed), flush=True)
        native_failed = [name for name in failed if name in native]
        fly_proofs = {row["checks"][0] for row in observed if row.get("placement") == "fly"}
        rows = [*native_shard_checks(native_failed, fly_options),
                *rerun_failed([name for name in failed if name not in native], fly_options,
                    **({"fly_proofs": fly_proofs} if fly_proofs else {}),
                    **release_browser_proof.options(failed, artifact_root))]
        retained = remote_rows(observed)
        final = outcome([*retained, *rows])
        blockers = [item for row in rows for item in row.get("infrastructure_blockers", [])]
        # Any first-attempt red that is not a latency deadline, a retained
        # remote red included, keeps every rerun from rescuing anything.
        latency = all(latency_only(row) for row in observed if row["exit_code"] != 0)
        if blockers or not latency:
            final = first  # an unobserved or non-latency rerun cannot erase the original red
        rescued = [name for name in failed if latency and not blockers and rerun_green(name, rows)]
        passed = rescued == failed and all(row["exit_code"] == 0 for row in [*retained, *rows])
        rerun = {"checks": rows, "first_attempt": first, "rescued": rescued,
                 "latency_deadline_only": latency}
        flaky = flaky_under_load(rescued, observed, rows)
    verdict = {"schema": "agentos.gate-verdict.v1", "passed": passed, **final,
               "complete": True,
               "fly_reconciliation_complete": all(row.get("fly_reconciliation_complete") is True
                   for row in [*results, *((rerun or {}).get("checks", []))]
                   if row.get("runner") == "tools/test_gate.py"),
               "infrastructure_blockers": blockers,
               "shard_status": [status for row in results for status in row.get("shard_status", [])],
               "checks": results,
               "timing": {"relationship": "smoke_then_shards_and_pool_overlap" if overlapping
                          else "smoke_then_sharded_modules_then_pool", "checks": results},
               "scope": scope,
               "executed_checks": executed,
               "required_checks": [name for name in dict.fromkeys([*required, *([] if args.focused else SMOKE_CHECKS)])
                                   if name not in not_applicable],
               "proof_artifact": {"kind": "fly_gate", "image": args.fly_image} if args.fly_image else None,
               "deferred_checks": deferred, "macos_advisory": advisory,
               # Deploy-gate deferrals this host cannot avoid: name -> reason.
               "not_applicable": not_applicable,
               "qualified_test_routes": qualified_routes}
    fallbacks = [{"check": item["check"], "reason": item["reason"]}
                 for row in results for item in row.get("fly_fallback") or []]
    if fallbacks:
        verdict["fly_fallbacks"] = fallbacks
    if rerun is not None:
        verdict["rerun"] = rerun
    if flaky:
        verdict["flaky_under_load"] = flaky
    retried = [row["checks"][0] for row in smoke if "retry" in row]
    if retried:
        verdict["smoke_retries"] = retried
    verdict = redact_diagnostics(verdict)
    if args.verdict_path:
        args.verdict_path.parent.mkdir(parents=True, exist_ok=True)
        args.verdict_path.write_text(json.dumps(verdict, sort_keys=True) + "\n")
    print(json.dumps(verdict, sort_keys=True), flush=True)
    return 0 if passed else 75 if blockers and not final["failed_modules"] and not final["wedged_modules"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
