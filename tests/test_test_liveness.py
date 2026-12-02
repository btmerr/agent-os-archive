"""Elapsed-time polling characterization and wait_until hang diagnostics.

The six named test modules converted by this mission wait on observable
signals. Remaining manual elapsed-time polling loops elsewhere are
inventoried: a new loop, a disappeared loop, or an exception without a
duration-policy or performance contract fails the gate.
"""

from __future__ import annotations

import ast
import re
import threading
import unittest
from pathlib import Path
from unittest import mock

from tests.support import load_scaled, wait_until

ROOT = Path(__file__).resolve().parents[1]
TESTS = ROOT / "tests"

SCOPED_MODULES = frozenset({
    "test_checkpoint_review.py",
    "test_verification_preflight.py",
    "test_flight_recorder.py",
    "test_supervisor.py",
    "test_planning_jobs.py",
    "test_retry_run.py",
})

CONTRACT_RE = re.compile(r"^(duration-policy|performance): ")

# Remaining manual elapsed-time polling loops outside the six converted
# modules. count is the number of matching loops in that function.
RETAINED_ELAPSED_POLLS = {
    ("test_brain.py",
     "test_real_service_intent_to_delivery_and_reconstructed_replay"): {
        "count": 1,
        "contract": (
            "duration-policy: hang-diagnostic wall bound polling mission "
            "state to a terminal reducer state; conversion is outside this "
            "mission's six named modules"),
    },
    ("test_brain_server.py", "test_error_is_contained_and_reported"): {
        "count": 2,
        "contract": (
            "duration-policy: hang-diagnostic wall bound polling driver "
            "status and brain.runs; conversion is outside this mission's "
            "six named modules"),
    },
    ("test_brain_server.py",
     "test_progress_chain_is_not_stopped_by_an_action_count"): {
        "count": 1,
        "contract": (
            "duration-policy: hang-diagnostic wall bound polling brain "
            "action count and driver idle; conversion is outside this "
            "mission's six named modules"),
    },
    ("test_brain_server.py",
     "test_rejected_response_failure_reaches_last_result"): {
        "count": 1,
        "contract": (
            "duration-policy: hang-diagnostic wall bound polling driver "
            "failure status; conversion is outside this mission's six "
            "named modules"),
    },
    ("test_brain_server.py",
     "test_retryable_turn_retries_without_an_external_wake"): {
        "count": 1,
        "contract": (
            "duration-policy: hang-diagnostic wall bound polling brain.runs "
            "across a retryable turn; conversion is outside this mission's "
            "six named modules"),
    },
    ("test_brain_server.py", "test_runs_only_on_wake_or_digest_change"): {
        "count": 3,
        "contract": (
            "duration-policy: hang-diagnostic wall bound polling brain.runs "
            "across wake and digest changes; conversion is outside this "
            "mission's six named modules"),
    },
    ("test_brain_server.py",
     "test_settled_restart_checkpoint_suppresses_stable_replay"): {
        "count": 1,
        "contract": (
            "duration-policy: hang-diagnostic wall bound polling brain.runs "
            "after a settled restart; conversion is outside this mission's "
            "six named modules"),
    },
    ("test_brain_server.py", "test_wake_during_an_active_run_is_not_lost"): {
        "count": 1,
        "contract": (
            "duration-policy: hang-diagnostic wall bound polling brain.runs "
            "across an in-flight wake; conversion is outside this mission's "
            "six named modules"),
    },
    ("test_creator_flow.py",
     "test_existing_matching_clone_is_registered_without_overwrite"): {
        "count": 1,
        "contract": (
            "duration-policy: hang-diagnostic wall bound polling a registry "
            "job to completion; conversion is outside this mission's six "
            "named modules"),
    },
    ("test_decision_card_detail.py", "_to_draft_ready"): {
        "count": 1,
        "contract": (
            "duration-policy: hang-diagnostic wall bound polling mission "
            "state to DRAFT_READY; conversion is outside this mission's "
            "six named modules"),
    },
    ("test_engine_health.py",
     "test_daily_refresh_dedupes_and_is_nonblocking"): {
        "count": 1,
        "contract": (
            "duration-policy: hang-diagnostic wall bound polling canary "
            "result presence; conversion is outside this mission's six "
            "named modules"),
    },
    ("test_kimi.py",
     "test_recorded_provider_exit_is_authoritative_through_supervisor"): {
        "count": 1,
        "contract": (
            "duration-policy: hang-diagnostic wall bound polling supervisor "
            "outcome; conversion is outside this mission's six named modules"),
    },
    ("test_opencode.py",
     "test_per_run_setup_then_supervisor_launch_succeeds"): {
        "count": 1,
        "contract": (
            "duration-policy: hang-diagnostic wall bound polling supervisor "
            "outcome; conversion is outside this mission's six named modules"),
    },
    ("test_parallel.py", "_wait"): {
        "count": 1,
        "contract": (
            "duration-policy: hang-diagnostic wall bound polling mission "
            "state; conversion is outside this mission's six named modules"),
    },
    ("test_planning_interview.py",
     "test_durable_new_idea_then_single_reply_job"): {
        "count": 1,
        "contract": (
            "duration-policy: hang-diagnostic iteration bound polling a "
            "planning job to a terminal status; conversion is outside this "
            "mission's six named modules"),
    },
    ("test_planning_interview.py",
     "test_null_proposal_job_retains_body_and_failure_stream"): {
        "count": 1,
        "contract": (
            "duration-policy: hang-diagnostic iteration bound polling a "
            "planning job to error; conversion is outside this mission's "
            "six named modules"),
    },
    ("test_prospective_merge_gate.py", "_start_on_service"): {
        "count": 1,
        "contract": (
            "duration-policy: hang-diagnostic wall bound polling mission "
            "state to DRAFT_READY; conversion is outside this mission's "
            "six named modules"),
    },
    ("test_repositories.py",
     "test_linking_a_legacy_registry_persists_canonical_keys"): {
        "count": 1,
        "contract": (
            "duration-policy: hang-diagnostic wall bound polling a registry "
            "job to completion; conversion is outside this mission's six "
            "named modules"),
    },
    ("test_worker.py", "_wait_for_text"): {
        "count": 1,
        "contract": (
            "duration-policy: bounded wall-clock poll of a pid file's text "
            "for up to timeout seconds (default 5.0), sleeping 0.02s between "
            "reads, so tests observe the worker's own pid publication "
            "instead of hanging when it never writes"),
    },
    ("test_worker.py", "_wait_until_dead"): {
        "count": 1,
        "contract": (
            "duration-policy: bounded wall-clock poll of a worker pid's "
            "liveness via os.kill(pid, 0) for up to timeout seconds "
            "(default 5.0), sleeping 0.02s between checks, so tests observe "
            "the worker's own process exit instead of hanging when it never "
            "dies"),
    },
}

# Non-loop duration-policy and performance assertions that this mission
# must keep. They are not elapsed-time polling verdicts.
DURATION_POLICY_EXCEPTIONS = {
    ("test_supervisor.py",
     "test_elapsed_time_never_terminates_or_fails_a_run"): (
        "duration-policy: timeout_seconds=0.05 must not terminate or fail a "
        "still-alive run when observed after 0.2s"),
    ("test_flight_recorder.py",
     "test_full_queue_drops_and_counts_instead_of_blocking"): (
        "performance: record() on a full queue returns in under 0.1s and "
        "counts a drop instead of blocking"),
    ("test_checkpoint_review.py",
     "test_wedged_idle_output_advancing_never_triggers"): (
        "duration-policy: idle_window_seconds()=0.15s must "
        "exceed the provider echo cadence of 0.05s so sampling faster than "
        "real progress cannot read a false (0, 0) window"),
}


def _attr_name(node):
    if isinstance(node, ast.Attribute):
        return node.attr
    if isinstance(node, ast.Name):
        return node.id
    return None


def _uses_clock(node):
    for child in ast.walk(node):
        if isinstance(child, ast.Call):
            name = _attr_name(child.func)
            if name == "monotonic":
                return True
            if name == "time" and isinstance(child.func, ast.Attribute):
                return True
        if isinstance(child, ast.Name) and child.id == "deadline":
            return True
    return False


def _walk_direct(node, predicate):
    for child in ast.iter_child_nodes(node):
        if isinstance(child, (ast.While, ast.For, ast.FunctionDef,
                              ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        if predicate(child) or _walk_direct(child, predicate):
            return True
    return False


def _has_direct_sleep(loop):
    def is_sleep(node):
        return isinstance(node, ast.Call) and _attr_name(node.func) == "sleep"

    for stmt in list(loop.body) + list(loop.orelse or []):
        if isinstance(stmt, (ast.While, ast.For)):
            continue
        if is_sleep(stmt) or _walk_direct(stmt, is_sleep):
            return True
    return False


def _uses_clock_direct(loop):
    if isinstance(loop, ast.While) and _uses_clock(loop.test):
        return True
    for stmt in list(loop.body) + list(loop.orelse or []):
        if isinstance(stmt, (ast.While, ast.For)):
            continue
        if _uses_clock(stmt):
            return True
    return False


def _is_range_for(node):
    return (
        isinstance(node, ast.For)
        and isinstance(node.iter, ast.Call)
        and _attr_name(node.iter.func) == "range"
    )


def _enclosing_function(tree, target):
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for child in ast.walk(node):
                if child is target:
                    return node.name
    return "<module>"


def find_elapsed_polls_from_source(filename, source):
    """Return {(filename, function): [lineno, ...]} for elapsed-time polls."""
    tree = ast.parse(source)
    found = {}
    for node in ast.walk(tree):
        match = False
        if isinstance(node, ast.While):
            match = _has_direct_sleep(node) and _uses_clock_direct(node)
        elif isinstance(node, ast.For) and _is_range_for(node):
            match = _has_direct_sleep(node)
        if not match:
            continue
        key = (filename, _enclosing_function(tree, node))
        found.setdefault(key, []).append(node.lineno)
    return found


def find_elapsed_polls(tests_dir=TESTS):
    found = {}
    for path in sorted(tests_dir.glob("test_*.py")):
        source = path.read_text(encoding="utf-8")
        found.update(find_elapsed_polls_from_source(path.name, source))
    return found


def check_inventory(found, retained):
    """Return failure messages comparing live loops to the retained map."""
    failures = []
    found_keys = set(found)
    retained_keys = set(retained)
    for key in sorted(found_keys - retained_keys):
        lines = ", ".join(str(n) for n in found[key])
        failures.append(
            f"unlisted elapsed-time polling loop: {key[0]}:{key[1]} "
            f"(lines {lines}). Add a retained exception that states the "
            "duration-policy or performance contract it tests, or convert "
            "the loop to wait_until / an observable signal.")
    for key in sorted(retained_keys - found_keys):
        failures.append(
            f"stale elapsed-time polling exception: {key[0]}:{key[1]} "
            "is inventoried but no matching loop remains. Remove the entry.")
    for key in sorted(found_keys & retained_keys):
        meta = retained[key]
        contract = meta.get("contract") or ""
        if not CONTRACT_RE.match(contract):
            failures.append(
                f"exception {key[0]}:{key[1]} lacks a duration-policy or "
                "performance contract")
        expected = meta.get("count")
        live = len(found[key])
        if expected != live:
            failures.append(
                f"elapsed-time polling count mismatch: {key[0]}:{key[1]} "
                f"inventoried {expected}, found {live}")
    for key, meta in retained.items():
        if key in found:
            continue
        contract = (meta or {}).get("contract") or ""
        if not CONTRACT_RE.match(contract):
            failures.append(
                f"exception {key[0]}:{key[1]} lacks a duration-policy or "
                "performance contract")
    return failures


class ElapsedPollScannerFixtureTest(unittest.TestCase):
    def test_unlisted_loop_fails(self):
        source = (
            "import time\n"
            "def test_x():\n"
            "    deadline = time.monotonic() + 1\n"
            "    while time.monotonic() < deadline:\n"
            "        time.sleep(0.01)\n"
        )
        found = find_elapsed_polls_from_source("test_x.py", source)
        failures = check_inventory(found, {})
        self.assertTrue(any("unlisted" in item for item in failures))

    def test_stale_entry_fails(self):
        retained = {
            ("test_x.py", "test_x"): {
                "count": 1,
                "contract": "duration-policy: leftover",
            },
        }
        failures = check_inventory({}, retained)
        self.assertTrue(any("stale" in item for item in failures))

    def test_missing_contract_fails(self):
        source = (
            "import time\n"
            "def test_x():\n"
            "    deadline = time.monotonic() + 1\n"
            "    while time.monotonic() < deadline:\n"
            "        time.sleep(0.01)\n"
        )
        found = find_elapsed_polls_from_source("test_x.py", source)
        retained = {
            ("test_x.py", "test_x"): {"count": 1, "contract": "because"},
        }
        failures = check_inventory(found, retained)
        self.assertTrue(any("lacks a duration-policy" in item
                            for item in failures))

    def test_range_sleep_is_detected_and_nested_wrapper_is_not(self):
        source = (
            "import time\n"
            "def test_x():\n"
            "    for case in items:\n"
            "        deadline = time.monotonic() + 1\n"
            "        while time.monotonic() < deadline:\n"
            "            time.sleep(0.01)\n"
            "    for _ in range(20):\n"
            "        time.sleep(0.01)\n"
        )
        found = find_elapsed_polls_from_source("test_x.py", source)
        lines = found[("test_x.py", "test_x")]
        self.assertEqual(len(lines), 2)

    def test_matching_inventory_passes(self):
        source = (
            "import time\n"
            "def test_x():\n"
            "    deadline = time.monotonic() + 1\n"
            "    while time.monotonic() < deadline:\n"
            "        time.sleep(0.01)\n"
        )
        found = find_elapsed_polls_from_source("test_x.py", source)
        retained = {
            ("test_x.py", "test_x"): {
                "count": 1,
                "contract": "duration-policy: fixture hang bound",
            },
        }
        self.assertEqual(check_inventory(found, retained), [])


class LiveElapsedPollInventoryTest(unittest.TestCase):
    def test_retained_inventory_matches_live_loops(self):
        found = find_elapsed_polls()
        failures = check_inventory(found, RETAINED_ELAPSED_POLLS)
        if failures:
            self.fail("\n".join(failures))

    def test_scoped_modules_have_no_retained_elapsed_polls(self):
        for filename, _function in RETAINED_ELAPSED_POLLS:
            self.assertNotIn(filename, SCOPED_MODULES)
        found = find_elapsed_polls()
        scoped = [key for key in found if key[0] in SCOPED_MODULES]
        self.assertEqual(scoped, [])

    def test_duration_policy_exceptions_exist_with_contracts(self):
        for (filename, function), contract in DURATION_POLICY_EXCEPTIONS.items():
            self.assertRegex(contract, CONTRACT_RE)
            path = TESTS / filename
            tree = ast.parse(path.read_text(encoding="utf-8"))
            names = {
                node.name for node in ast.walk(tree)
                if isinstance(node, ast.FunctionDef)
            }
            self.assertIn(function, names, filename)


class WaitUntilDiagnosticsTest(unittest.TestCase):
    def test_unreachable_condition_names_signal_stacks_and_evidence(self):
        stuck = threading.Event()

        def blocker():
            stuck.wait()

        thread = threading.Thread(
            target=blocker, name="liveness-blocker", daemon=True)
        thread.start()
        try:
            with self.assertRaises(AssertionError) as raised:
                wait_until(
                    lambda: False,
                    timeout=0.05,
                    describe=lambda: "missing signal: drain-complete",
                    evidence=lambda: {"pid": 4242, "state": "RUNNING"},
                )
        finally:
            stuck.set()
            thread.join(1)
        message = str(raised.exception)
        self.assertIn("missing signal: drain-complete", message)
        self.assertIn("4242", message)
        self.assertIn("RUNNING", message)
        self.assertIn("liveness-blocker", message)
        self.assertIn("live threads:", message)

    def test_delayed_signal_completes_under_simulated_load(self):
        ready = threading.Event()
        with mock.patch(
                "tests.support.os.getloadavg",
                return_value=(40.0, 0.0, 0.0)), \
                mock.patch("tests.support.os.cpu_count", return_value=1):
            scaled = load_scaled(2.0)
            self.assertEqual(scaled, 20.0)
            timer = threading.Timer(0.05, ready.set)
            timer.daemon = True
            timer.start()
            wait_until(
                ready.is_set,
                timeout=scaled,
                describe=lambda: (
                    "delayed Event never set under simulated load"),
                evidence=lambda: {"event_set": ready.is_set()},
            )
        self.assertTrue(ready.is_set())

    def test_delayed_counter_is_an_observable_completion_signal(self):
        state = {"written": 0}

        def bump():
            state["written"] = 2

        timer = threading.Timer(0.05, bump)
        timer.daemon = True
        timer.start()
        wait_until(
            lambda: state["written"] >= 2 or None,
            describe=lambda: f"counter never reached 2: {state}",
            evidence=lambda: dict(state),
        )
        self.assertEqual(state["written"], 2)


if __name__ == "__main__":
    unittest.main()
