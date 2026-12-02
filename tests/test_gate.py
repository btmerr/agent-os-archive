"""Regression tests for tools/test_gate.py's shard watchdog."""

from __future__ import annotations

import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest import mock

from agentos.runner import fly_gate

ROOT = Path(__file__).resolve().parents[1]
GATE_MANIFEST = ROOT / "tests/gate_manifest.json"


def load_test_gate():
    spec = importlib.util.spec_from_file_location(
        "test_gate_tool", ROOT / "tools/test_gate.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# A synthetic pid/pgid far outside any real PID range, so the default
# kill_tree's os.killpg() reliably raises ProcessLookupError rather than
# ever risking a real process group on the machine running the test.
_FAKE_PID_BASE = 900_000_000


class StubShardProcess:
    """A fake Popen standing in for one shard's `python -m unittest`.

    returncode stays None ("still running") until either kill() is called
    -- simulating the watchdog killing a wedged shard -- or alive_seconds
    elapses, simulating a shard that finishes on its own.
    """

    def __init__(self, command, *, pid, returncode=None, alive_seconds=None,
                 output_file=None, output_per_poll=b""):
        self.args = command
        self.pid = pid
        self.returncode = returncode
        self._deadline = (
            None if alive_seconds is None
            else time.monotonic() + alive_seconds
        )
        self.terminated = False
        self.killed = False
        self.aborted = False
        self.output_file = output_file
        self.output_per_poll = output_per_poll

    def poll(self):
        if self.returncode is None and self.output_per_poll:
            self.output_file.write(self.output_per_poll)
            self.output_file.flush()
        if (self.returncode is None and self._deadline is not None
                and time.monotonic() >= self._deadline):
            self.returncode = 0
        return self.returncode

    def terminate(self):
        self.terminated = True
        if self.returncode is None:
            self.returncode = -15

    def kill(self):
        self.killed = True
        self.returncode = -9

    def send_signal(self, sig):
        # SIGABRT with PYTHONFAULTHANDLER armed: the real shard dumps all
        # thread stacks to stderr and dies. The stub just dies.
        self.aborted = True
        if self.returncode is None:
            self.returncode = -6

    def wait(self, timeout=None):
        if self.returncode is None:
            raise subprocess.TimeoutExpired(self.args, timeout)
        return self.returncode


def _padded_popen(behaviors, shard_count):
    """Build a popen() stub: behaviors[i] configures shard i, rest finish."""
    processes = []

    def popen(command, **kwargs):
        index = len(processes)
        kwargs_for_index = dict(
            behaviors[index] if index < len(behaviors) else {"returncode": 0}
        )
        output = kwargs_for_index.pop("output", "")
        process = StubShardProcess(
            command, pid=_FAKE_PID_BASE + index,
            output_file=kwargs["stdout"], **kwargs_for_index)
        kwargs["stdout"].write(output.encode())
        kwargs["stdout"].flush()
        processes.append(process)
        return process

    return popen, processes


class WedgedShardWatchdogTests(unittest.TestCase):
    def setUp(self):
        self.gate = load_test_gate()
        self.lanes = (("test_a",), ("test_b",)) + ((),) * (
            self.gate.SHARD_COUNT - 2)

    def test_silent_window_limit_preserves_observed_git_margin(self):
        self.assertEqual(self.gate.WATCHDOG_WEDGE_WINDOWS, 8)

    def _run_gate_bounded(self, popen, cpu_time_reader, verdict_path=None,
                          modules=("test_a", "test_b")):
        """Run run_gate() on a worker thread with a hard wall-clock bound.

        run_gate() blocks synchronously until every shard is done. If the
        watchdog fix regresses back to hanging on a wedged shard's
        process.wait(), this fails the test instead of hanging the suite.
        """
        result_box = {}
        stdout, stderr = io.StringIO(), io.StringIO()

        def target():
            with mock.patch.object(
                        self.gate, "WATCHDOG_POLL_SECONDS", 0.001), \
                    mock.patch.object(
                        self.gate, "WATCHDOG_REPORT_SECONDS", 0.002), \
                    mock.patch("sys.stdout", stdout), \
                    mock.patch("sys.stderr", stderr):
                result_box["result"] = self.gate.run_gate(
                    modules=list(modules),
                    popen=popen,
                    cpu_time_reader=cpu_time_reader,
                    verdict_path=verdict_path,
                    lane_map=self.lanes,
                )

        thread = threading.Thread(target=target)
        thread.start()
        thread.join(timeout=5)
        self.assertFalse(
            thread.is_alive(),
            "run_gate did not return within 5s; the watchdog never "
            "unblocked the wait loop for the wedged shard")
        return result_box.get("result"), stdout.getvalue(), stderr.getvalue()

    def test_flat_cpu_and_output_shard_is_killed_and_reported(self):
        popen, processes = _padded_popen(
            [{"returncode": None}, {"returncode": 0}], self.gate.SHARD_COUNT)

        def cpu_time_reader(pid):
            return 0.0  # never advances -- always a flat CPU sample

        result, stdout, stderr = self._run_gate_bounded(popen, cpu_time_reader)

        self.assertEqual(result, 1)
        # SIGABRT (stack-dumping) is the first response; the tree kill is
        # only the escalation when the abort does not take the shard down.
        self.assertTrue(processes[0].aborted)
        self.assertFalse(processes[0].killed)
        self.assertIn("cause=wedged_shard", stderr)
        self.assertIn("modules=[test_a]", stderr)
        self.assertIn("1:exit=-6(cause=wedged_shard)[test_a]", stderr)

    def test_silent_high_cpu_shard_is_aborted_with_structured_diagnosis(self):
        # CPU advances above the retired 0.5-second trickle threshold every
        # window, but zero output still makes the shard wedged.
        popen, processes = _padded_popen(
            [{"returncode": None}, {"returncode": 0}], self.gate.SHARD_COUNT)
        ticks = [0.0]

        def cpu_time_reader(pid):
            ticks[0] += 1.0
            return ticks[0]

        with tempfile.TemporaryDirectory() as directory:
            verdict_path = Path(directory) / "verdict.json"
            result, stdout, stderr = self._run_gate_bounded(
                popen, cpu_time_reader, verdict_path)
            verdict = json.loads(verdict_path.read_text())

        self.assertEqual(result, 1)
        self.assertTrue(processes[0].aborted)
        self.assertIn("cause=wedged_shard", stdout)
        self.assertIn("modules=test_a", stdout)
        self.assertIn("dumping thread stacks", stdout)
        self.assertIn("1:exit=-6(cause=wedged_shard)[test_a]", stderr)
        self.assertEqual(verdict["failed_modules"], ["test_a"])
        self.assertEqual(verdict["wedged_modules"], ["test_a"])
        self.assertIn(
            "cause=wedged_shard", verdict["shard_status"][0]["status"])

    def test_wedged_shard_is_named_in_structured_verdict(self):
        popen, _ = _padded_popen(
            [{"returncode": None}, {"returncode": 0}],
            self.gate.SHARD_COUNT,
        )
        with tempfile.TemporaryDirectory() as directory:
            verdict_path = Path(directory) / "verdict.json"
            result, _, _ = self._run_gate_bounded(
                popen, lambda _pid: 0.0, verdict_path)
            verdict = json.loads(verdict_path.read_text())
        self.assertEqual(result, 1)
        self.assertFalse(verdict["passed"])
        self.assertEqual(verdict["wedged_modules"], ["test_a"])
        self.assertIn(
            "cause=wedged_shard", verdict["shard_status"][0]["status"])

    def test_red_exit_does_not_stop_a_slow_green_sibling(self):
        # Complete-evidence rule: shard 1 goes red immediately; shard 2 is
        # still working. The sibling must reach its own green verdict, and
        # the verdict must blame only the red lane.
        popen, processes = _padded_popen(
            [{"returncode": 1,
              "output": "FAIL: test_one (test_a.Example.test_one)\n"},
             {"returncode": None, "alive_seconds": 0.05,
              "output_per_poll": b"."}],
            self.gate.SHARD_COUNT)
        cpu_totals = {"value": 0.0}

        def cpu_time_reader(pid):
            # CPU remains available as a diagnostic; emitted output is the
            # watchdog's proof that the slow sibling keeps progressing.
            cpu_totals["value"] += 1.0
            return cpu_totals["value"]

        with tempfile.TemporaryDirectory() as directory:
            verdict_path = Path(directory) / "verdict.json"
            result, stdout, stderr = self._run_gate_bounded(
                popen, cpu_time_reader, verdict_path)
            verdict = json.loads(verdict_path.read_text())

        self.assertEqual(result, 1)
        self.assertIn("siblings continue to their own verdicts", stdout)
        self.assertFalse(processes[1].terminated)
        self.assertFalse(processes[1].killed)
        self.assertEqual(processes[1].returncode, 0)
        self.assertEqual(verdict["failed_modules"], ["test_a"])
        self.assertEqual(verdict["wedged_modules"], [])
        self.assertEqual(
            verdict["shard_status"][0]["status"], "exit=1")
        self.assertEqual(
            verdict["shard_status"][1]["status"], "exit=0")

    def test_mixed_wedge_red_and_slow_green_all_reach_terminal_outcomes(self):
        # One wedged shard, one ordinary red, one slow green in a single
        # gate: only the wedged process is aborted, the red and the green
        # both finish on their own, and the verdict carries the COMPLETE
        # evidence — both failed lanes plus the wedged lane by name.
        self.lanes = (("test_a",), ("test_b",), ("test_c",)) + ((),) * (
            self.gate.SHARD_COUNT - 3)
        popen, processes = _padded_popen(
            [{"returncode": None},
             {"returncode": 1,
              "output": "FAIL: test_two (test_b.Example.test_two)\n"},
             {"returncode": None, "alive_seconds": 0.05,
              "output_per_poll": b"."}],
            self.gate.SHARD_COUNT)
        cpu_totals = {"value": 0.0}

        def cpu_time_reader(pid):
            if pid == _FAKE_PID_BASE:
                return 0.0  # the wedged shard: flat forever
            cpu_totals["value"] += 1.0
            return cpu_totals["value"]

        with tempfile.TemporaryDirectory() as directory:
            verdict_path = Path(directory) / "verdict.json"
            result, stdout, stderr = self._run_gate_bounded(
                popen, cpu_time_reader, verdict_path,
                modules=("test_a", "test_b", "test_c"))
            verdict = json.loads(verdict_path.read_text())

        self.assertEqual(result, 1)
        self.assertTrue(processes[0].aborted)
        self.assertFalse(processes[1].aborted)
        self.assertFalse(processes[2].aborted)
        self.assertFalse(processes[2].terminated)
        self.assertFalse(processes[2].killed)
        self.assertEqual(processes[2].returncode, 0)
        self.assertEqual(verdict["failed_modules"], ["test_a", "test_b"])
        self.assertEqual(verdict["wedged_modules"], ["test_a"])
        self.assertEqual(verdict["failing_tests"],
                         ["test_b.Example.test_two"])
        statuses = [item["status"] for item in verdict["shard_status"][:3]]
        self.assertEqual(statuses[0], "exit=-6(cause=wedged_shard)")
        self.assertEqual(statuses[1], "exit=1")
        self.assertEqual(statuses[2], "exit=0")
        for item in verdict["shard_status"]:
            self.assertNotEqual(item["status"], "STOPPED_AFTER_FAILURE")

    def test_output_growth_resets_silent_window_count(self):
        popen, processes = _padded_popen(
            [{"returncode": None, "alive_seconds": 0.05,
              "output_per_poll": b"."},
             {"returncode": 0}],
            self.gate.SHARD_COUNT,
        )
        cpu_totals = {"value": 0.0}

        def cpu_time_reader(pid):
            if pid != _FAKE_PID_BASE:
                return 0.0
            # CPU activity is irrelevant; output proves progress and resets
            # the consecutive silent-window counter.
            cpu_totals["value"] += 0.5
            return cpu_totals["value"]

        result, stdout, stderr = self._run_gate_bounded(popen, cpu_time_reader)

        self.assertFalse(processes[0].killed)
        self.assertFalse(processes[0].terminated)
        self.assertNotIn("wedged_shard", stderr)
        self.assertEqual(result, 0)


class GateVerdictTests(unittest.TestCase):
    def setUp(self):
        self.gate = load_test_gate()

    def _run(self, *, modules, lanes, behaviors, verdict_path=None):
        popen, _ = _padded_popen(behaviors, self.gate.SHARD_COUNT)
        stdout, stderr = io.StringIO(), io.StringIO()
        with mock.patch("sys.stdout", stdout), \
                mock.patch("sys.stderr", stderr):
            result = self.gate.run_gate(
                modules=modules, popen=popen, verdict_path=verdict_path,
                lane_map=lanes)
        return result, stdout.getvalue(), stderr.getvalue()

    def test_red_verdict_uses_parsed_unittest_ids(self):
        lanes = (("test_a", "test_b"),) + ((),) * 9
        output = (
            "FAIL: test_one (test_a.Example.test_one)\n"
            "ERROR: test_two (tests.test_b.Example.test_two)\n"
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "gate.json"
            result, _, _ = self._run(
                modules=["test_a", "test_b"], lanes=lanes,
                behaviors=[{"returncode": 1, "output": output}],
                verdict_path=path,
            )
            verdict = json.loads(path.read_text())
        self.assertEqual(result, 1)
        self.assertEqual(verdict["schema"], "agentos.gate-verdict.v1")
        self.assertFalse(verdict["passed"])
        self.assertEqual(verdict["failed_modules"], ["test_a", "test_b"])
        self.assertEqual(verdict["failing_tests"], [
            "test_a.Example.test_one", "tests.test_b.Example.test_two",
        ])
        self.assertEqual(
            [(row["module"], row["test"]) for row in verdict["failures"]],
            [("test_a", "test_a.Example.test_one"),
             ("test_b", "tests.test_b.Example.test_two")])
        self.assertIn("FAIL: test_one", verdict["failures"][0]["evidence"])
        self.assertIn("ERROR: test_two", verdict["failures"][1]["evidence"])
        self.assertEqual(len(verdict["shard_status"]), self.gate.SHARD_COUNT)

    def test_red_verdict_retains_but_does_not_misattribute_failure_shaped_output(self):
        # A validator's own FAIL:/ERROR:-shaped diagnostic prose ("license")
        # is never a real test id. It must not be invented as a second
        # failure of the real test, and (matching _run_offloaded_gate) it
        # must not be silently dropped either -- it stays conservatively
        # attributed to the shard's own group label.
        lanes = (("test_a",),) + ((),) * 9
        output = (
            "ERROR: license content check failed for LICENSE.txt\n"
            "FAIL: test_one (tests.test_a.Example.test_one)\n"
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "gate.json"
            result, _, _ = self._run(
                modules=["test_a"], lanes=lanes,
                behaviors=[{"returncode": 1, "output": output}],
                verdict_path=path,
            )
            verdict = json.loads(path.read_text())

        self.assertEqual(result, 1)
        self.assertIn("tests.test_a.Example.test_one", verdict["failing_tests"])
        self.assertIn("license", verdict["failing_tests"])
        rows = {row["test"]: row for row in verdict["failures"]}
        self.assertEqual(rows["tests.test_a.Example.test_one"]["module"], "test_a")
        self.assertIn(
            "FAIL: test_one", rows["tests.test_a.Example.test_one"]["evidence"])
        self.assertNotIn(
            "license", rows["tests.test_a.Example.test_one"]["evidence"])
        self.assertEqual(rows["license"]["module"], "test_a")

    def test_local_run_gate_conservative_rule_covers_unresolved_fixture_ids(self):
        # A disposable alpha fixture module fails an ordinary assertion in
        # both cases. A disposable beta fixture module either fails to load
        # (unittest's real unittest.loader._FailedTest id form -- not one
        # _module_for_test's prefix checks place in "beta_fixture") or emits
        # an id this parser can never place in any fixture module. Either
        # way the shared conservative rule must implicate the whole shard
        # instead of silently dropping beta_fixture's failure, including if
        # a future change teaches _module_for_test the loader-error form.
        lanes = (("alpha_fixture", "beta_fixture"),) + ((),) * 9
        alpha_line = "FAIL: test_thing (tests.alpha_fixture.Case.test_thing)\n"
        for beta_line, label in (
            ("ERROR: tests.beta_fixture "
             "(unittest.loader._FailedTest.tests.beta_fixture)\n",
             "loader-failure id"),
            ("ERROR: a completely unrecognized diagnostic line\n",
             "unplaceable id"),
        ):
            with self.subTest(label=label):
                with tempfile.TemporaryDirectory() as directory:
                    path = Path(directory) / "gate.json"
                    result, _, _ = self._run(
                        modules=["alpha_fixture", "beta_fixture"], lanes=lanes,
                        behaviors=[{"returncode": 1,
                                    "output": alpha_line + beta_line}],
                        verdict_path=path,
                    )
                    verdict = json.loads(path.read_text())
                self.assertEqual(result, 1)
                self.assertEqual(
                    verdict["failed_modules"], ["alpha_fixture", "beta_fixture"])
                self.assertIn(
                    "tests.alpha_fixture.Case.test_thing",
                    verdict["failing_tests"])
                # Implicating the whole shard must not cause the unresolved
                # id itself to be filtered out afterward: it lands in both
                # failing_tests and a failures row, attributed to the
                # shard's own group label -- the same representation
                # _run_offloaded_gate uses for an id it cannot place either.
                unresolved_id = {
                    "loader-failure id":
                        "unittest.loader._FailedTest.tests.beta_fixture",
                    "unplaceable id": "a",
                }[label]
                self.assertIn(unresolved_id, verdict["failing_tests"])
                rows = {row["test"]: row for row in verdict["failures"]}
                self.assertEqual(
                    rows[unresolved_id]["module"],
                    "alpha_fixture+beta_fixture")

    def test_two_red_shards_report_complete_evidence(self):
        # The whole point of removing the fail-fast: BOTH red lanes land in
        # one verdict, with both outputs printed, and every launched shard
        # carries a terminal exit status.
        lanes = (("test_a",), ("test_b",)) + ((),) * 8
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "gate.json"
            result, _, stderr = self._run(
                modules=["test_a", "test_b"], lanes=lanes,
                behaviors=[
                    {"returncode": 1,
                     "output": "FAIL: test_one (test_a.Example.test_one)\n"},
                    {"returncode": 1,
                     "output": "ERROR: test_two (test_b.Example.test_two)\n"},
                ],
                verdict_path=path,
            )
            verdict = json.loads(path.read_text())
        self.assertEqual(result, 1)
        self.assertEqual(verdict["failed_modules"], ["test_a", "test_b"])
        self.assertEqual(verdict["failing_tests"], [
            "test_a.Example.test_one", "test_b.Example.test_two",
        ])
        self.assertIn("test_a.Example.test_one", stderr)
        self.assertIn("test_b.Example.test_two", stderr)
        for item in verdict["shard_status"]:
            self.assertTrue(item["status"].startswith("exit="))

    def test_launch_failure_still_invalidates_gate_and_reaps_children(self):
        # A partially launched gate is invalid regardless of sibling
        # completion rules: the launch error is the reported cause and the
        # already-spawned shards are reaped.
        lanes = (("test_a",), ("test_b",)) + ((),) * 8
        launched = []

        def popen(command, **kwargs):
            if launched:
                raise OSError("spawn failed")
            process = StubShardProcess(
                command, pid=_FAKE_PID_BASE, returncode=None)
            launched.append(process)
            return process

        stdout, stderr = io.StringIO(), io.StringIO()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "gate.json"
            with mock.patch("sys.stdout", stdout), \
                    mock.patch("sys.stderr", stderr):
                result = self.gate.run_gate(
                    modules=["test_a", "test_b"], popen=popen,
                    verdict_path=path, lane_map=lanes)
            verdict = json.loads(path.read_text())
        self.assertEqual(result, 1)
        self.assertIn("shard launch/crash error", stderr.getvalue())
        self.assertTrue(launched[0].terminated or launched[0].killed)
        self.assertFalse(verdict["passed"])
        self.assertEqual(verdict["shard_status"][1]["status"], "NOT_STARTED")

    def test_unparsed_red_shard_fails_closed_to_all_its_modules(self):
        lanes = (("test_a", "test_b"),) + ((),) * 9
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "gate.json"
            result, _, _ = self._run(
                modules=["test_a", "test_b"], lanes=lanes,
                behaviors=[{"returncode": 1, "output": "process crashed\n"}],
                verdict_path=path,
            )
            verdict = json.loads(path.read_text())
        self.assertEqual(result, 1)
        self.assertEqual(verdict["failed_modules"], ["test_a", "test_b"])
        self.assertTrue(verdict["failed_modules"])

    def test_green_verdict_has_empty_failure_evidence(self):
        lanes = (("test_a",),) + ((),) * 9
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "gate.json"
            result, _, _ = self._run(
                modules=["test_a"], lanes=lanes,
                behaviors=[{"returncode": 0}], verdict_path=path,
            )
            verdict = json.loads(path.read_text())
        self.assertEqual(result, 0)
        self.assertTrue(verdict["passed"])
        self.assertEqual(verdict["failed_modules"], [])
        self.assertEqual(verdict["wedged_modules"], [])
        self.assertEqual(verdict["failing_tests"], [])
        self.assertEqual(len(verdict["shard_status"]), self.gate.SHARD_COUNT)

    def test_flagless_run_has_unchanged_output_and_no_artifact(self):
        lanes = (("test_a",),) + ((),) * 9
        with tempfile.TemporaryDirectory() as directory:
            result, stdout, stderr = self._run(
                modules=["test_a"], lanes=lanes,
                behaviors=[{"returncode": 0}],
            )
            self.assertEqual(list(Path(directory).iterdir()), [])
        self.assertEqual(result, 0)
        self.assertIn("gate: PASS", stdout)
        self.assertEqual(stderr, "")

    def test_main_forwards_optional_verdict_path(self):
        path = Path("record.json")
        with mock.patch.object(self.gate, "scrub_ambient_agentos_env"), \
                mock.patch.object(self.gate, "run_gate", return_value=0) as run:
            self.assertEqual(
                self.gate.main(["--verdict-path", str(path)]), 0)
        self.assertEqual(run.call_args.kwargs["verdict_path"], path)

    def test_main_forwards_explicit_impacted_modules(self):
        with mock.patch.object(self.gate, "scrub_ambient_agentos_env"), \
                mock.patch.object(self.gate, "run_gate", return_value=0) as run:
            self.assertEqual(
                self.gate.main([
                    "--gate-module", "test_alpha",
                    "--gate-module", "test_beta",
                ]), 0)
        self.assertEqual(
            run.call_args.kwargs["modules"], ["test_alpha", "test_beta"])
        self.assertTrue(run.call_args.kwargs["partial_gate"])

    def test_partial_lane_map_preserves_registry_order_and_rejects_unknown(self):
        registry = self.gate.GateRegistry(
            (("test_a", "test_b"), ("test_c",)) + ((),) * 8,
            ("test_a", "test_b", "test_c"),
        )
        self.assertEqual(
            self.gate.partial_lane_map(["test_c", "test_a"], registry),
            (("test_a",), ("test_c",)) + ((),) * 8,
        )
        with self.assertRaisesRegex(RuntimeError, "unregistered"):
            self.gate.partial_lane_map(["test_missing"], registry)


def _put(url, data, *, method="PUT"):
    import urllib.error
    import urllib.request
    request = urllib.request.Request(url, data=data, method=method,
                                     headers={"Content-Length": str(len(data))})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=10) as response:
            return response.status
    except urllib.error.HTTPError as exc:
        return exc.code


class ShardOutputReceiverTest(unittest.TestCase):
    """Loopback HTTP proof of the receiver the Fly gate listens with on the core."""

    def test_receiver_keeps_each_shard_bounded_and_refuses_strangers(self):
        with fly_gate.ShardOutputReceiver("127.0.0.1", max_bytes=64) as receiver:
            url = receiver.url_for(3)
            self.assertTrue(url.startswith("http://127.0.0.1:"))
            self.assertTrue(url.endswith("/3"))
            self.assertIsNone(receiver.output(3))
            self.assertEqual(_put(url, "FAIL: one\nFAIL: two\n".encode()), 204)
            self.assertEqual(receiver.output(3), "FAIL: one\nFAIL: two\n")
            self.assertEqual(_put(url, b"replaced", method="POST"), 204)
            self.assertEqual(receiver.output(3), "replaced")
            self.assertEqual(_put(url, b"x" * 65), 413)
            self.assertEqual(receiver.output(3), "replaced")
            self.assertEqual(_put(url.rsplit("/", 2)[0] + "/wrong/3", b"body"), 404)
            self.assertEqual(_put(url[:-1] + "x", b"body"), 404)
            self.assertIsNone(receiver.output(4))
            self.assertEqual(_put(receiver.url_for(4), b"\xff\xfeFAIL"), 204)
            self.assertEqual(receiver.output(4), "\ufffd\ufffdFAIL")
        with self.assertRaises(RuntimeError):
            receiver.url_for(1)
        with self.assertRaises(ValueError):
            fly_gate.ShardOutputReceiver("")


class FlyWorkerOutputTests(unittest.TestCase):
    def setUp(self):
        self.gate = load_test_gate()

    def test_invalid_fly_options_never_run_locally_without_owner_choice(self):
        args = ['--fly-candidate', 'a' * 40, '--fly-image', 'unpinned',
                '--fly-app', 'app', '--fly-region', 'lax']
        for options in (args, args[:2]):
            with mock.patch.object(self.gate, 'run_gate') as run, \
                    mock.patch.object(self.gate, '_write_gate_verdict') as write:
                self.assertEqual(self.gate.main([*options, '--verdict-path', '/unused']), 75)
                self.assertFalse(write.call_args.kwargs['passed'])
                run.assert_not_called()
        with mock.patch.object(self.gate, 'run_gate', return_value=0) as run:
            self.assertEqual(self.gate.main([*args, '--fly-allow-local-fallback']), 0)
            self.assertIsNone(run.call_args.kwargs['fly_config'])

    def test_required_remote_infrastructure_retains_blocked_receipt(self):
        self.enterContext(mock.patch('agentos.runner.fly_gate.MACOS_RESULTS_ADVISORY', False))  # blocking mode
        # The red parity group runs on this host, as on the Mac gate host.
        self.enterContext(mock.patch.object(self.gate.platform, 'system', return_value='Darwin'))
        from tests.test_fly_gate_unit import config, FakeTransport, ShardVerdict
        for stage, mac_red, expected in [('stream', False, 75), ('cleanup', False, 75), ('stream', True, 1)]:
            modules = ['test_linux', 'test_sandbox'] if mac_red else ['test_linux']
            red = ShardVerdict(1, ('test_sandbox',), False, 'local_macos',
                              evidence=('tests.test_sandbox.Example.test_red',))
            with mock.patch('agentos.runner.fly_gate.FlyCliTransport', return_value=FakeTransport(fail_stage=stage)), \
                    mock.patch.object(self.gate, '_execute_module_group', return_value=red) as local, \
                    mock.patch.object(self.gate, '_write_gate_verdict') as write:
                code = self.gate._run_offloaded_gate(config=config(), token='',
                    shards=[modules], python='unused', verdict_path='/unused')
                self.assertEqual(code, expected)
                self.assertEqual(local.call_count, int(mac_red))
                evidence = write.call_args.kwargs
                self.assertFalse(evidence['passed'])
                self.assertEqual(evidence['failed_modules'], ['test_sandbox'] if mac_red else [])
                self.assertTrue(evidence['infrastructure_blockers'])

    @mock.patch('agentos.runner.fly_gate.MACOS_RESULTS_ADVISORY', True)  # advisory mode
    def test_red_macos_group_is_advisory_and_a_red_linux_shard_still_blocks(self):
        """Owner ruling 2026-11-16: the Mac never blocks; Linux shards decide."""
        from tests.test_fly_gate_unit import config, FakeTransport, ShardVerdict
        # The red parity group runs on this host, as on the Mac gate host.
        self.enterContext(mock.patch.object(self.gate.platform, 'system', return_value='Darwin'))
        red = ShardVerdict(1, ('test_sandbox',), False, 'local_macos',
                           evidence=('tests.test_sandbox.Example.test_red',))
        for linux_passed, expected in [(True, 0), (False, 1)]:
            transport = FakeTransport()
            if not linux_passed:
                transport.report = lambda machine_id: {
                    'schema': 'agentos.fly-shard-report.v1', 'passed': False,
                    'evidence': ['tests.test_linux.Case.test_red']}
            with self.subTest(linux_passed=linux_passed), tempfile.TemporaryDirectory() as directory, \
                    mock.patch('agentos.runner.fly_gate.FlyCliTransport', return_value=transport), \
                    mock.patch.object(self.gate, '_execute_module_group', return_value=red), \
                    mock.patch('sys.stdout', io.StringIO()) as out, mock.patch('sys.stderr', io.StringIO()):
                path = Path(directory) / 'verdict.json'
                code = self.gate._run_offloaded_gate(config=config(), token='',
                    shards=[['test_linux', 'test_sandbox']], python='unused', verdict_path=path)
                verdict = json.loads(path.read_text())
                self.assertEqual(code, expected)
                self.assertEqual(verdict['passed'], linux_passed)
                self.assertEqual(verdict['failed_modules'], [] if linux_passed else ['test_linux'])
                self.assertNotIn('tests.test_sandbox.Example.test_red', verdict['failing_tests'])
                [advisory] = verdict['macos_advisory']
                self.assertEqual((advisory['modules'], advisory['reason'], advisory['failing_tests']),
                                 (['test_sandbox'], 'macos_failed', ['tests.test_sandbox.Example.test_red']))
                self.assertIn('ADVISORY_FAIL:local_macos', [row['status'] for row in verdict['shard_status']])
                self.assertIn('macOS advisory (does not block)', out.getvalue())

    def test_noisy_worker_keeps_bounded_tail_and_terminal_report(self):
        limit = self.gate.FLY_DIAGNOSTIC_OUTPUT_CHARS
        output = "HEAD-MARKER\n" + ("x" * (limit + 100)) + "\nTAIL-MARKER\n"
        verdict = SimpleNamespace(
            output=output,
            passed=False,
            evidence=("tests.test_example.Case.test_failure",),
            timing=self.gate.unknown_timing(),
        )
        stdout = io.StringIO()

        with mock.patch.object(
                self.gate, "_execute_module_group", return_value=verdict), \
                mock.patch("sys.stdout", stdout):
            result = self.gate.run_fly_worker(modules=["test_example"])

        rendered = stdout.getvalue()
        self.assertEqual(result, 1)
        self.assertNotIn("HEAD-MARKER", rendered)
        self.assertIn("TAIL-MARKER", rendered)
        self.assertIn("leading diagnostic characters omitted", rendered)
        report_line = rendered.splitlines()[-1]
        self.assertTrue(report_line.startswith(self.gate.FLY_REPORT_PREFIX))
        report = json.loads(
            report_line.removeprefix(self.gate.FLY_REPORT_PREFIX))
        self.assertEqual(report, {
            "evidence": ["tests.test_example.Case.test_failure"],
            "passed": False,
            "schema": self.gate.FLY_SHARD_REPORT_SCHEMA,
            "timing": self.gate.unknown_timing(),
        })
        self.assertLess(len(rendered), limit + 1000)

    def test_fly_worker_uploads_its_complete_output_before_the_report(self):
        from agentos.runner.fly_gate import ShardOutputReceiver
        limit = self.gate.FLY_DIAGNOSTIC_OUTPUT_CHARS
        output = "HEAD-MARKER\nFAIL: a\n" + ("x" * (limit + 100)) + "\nFAIL: b\nTAIL-MARKER\n"
        verdict = SimpleNamespace(output=output, passed=False,
            evidence=("tests.test_example.Case.test_failure",), timing=self.gate.unknown_timing())
        with ShardOutputReceiver("127.0.0.1") as receiver:
            url = receiver.url_for(2)
            stdout = io.StringIO()
            with mock.patch.object(self.gate, "_execute_module_group", return_value=verdict), \
                    mock.patch("sys.stdout", stdout):
                self.assertEqual(self.gate.run_fly_worker(modules=["test_example"], output_url=url), 1)
            self.assertEqual(receiver.output(2), output)
            lines = stdout.getvalue().splitlines()
            self.assertTrue(lines[0].startswith(self.gate.FLY_REPORT_PREFIX))
            self.assertEqual(lines[0], lines[-1])
            self.assertTrue(lines[1].startswith("fly worker: shard output uploaded bytes="), lines[1])
            self.assertNotIn("HEAD-MARKER", stdout.getvalue())
            closed = url.replace(f":{receiver._server.server_address[1]}/", ":1/")
        stdout = io.StringIO()
        with mock.patch.object(self.gate, "_execute_module_group", return_value=verdict), \
                mock.patch("sys.stdout", stdout):
            self.assertEqual(self.gate.run_fly_worker(modules=["test_example"], output_url=closed), 1)
        lines = stdout.getvalue().splitlines()
        self.assertEqual(lines[0], lines[-1])
        self.assertTrue(lines[1].startswith("fly worker: shard output upload failed:"), lines[1])
        self.assertLessEqual(len(lines), self.gate.FLY_DIAGNOSTIC_OUTPUT_LINES + 3)
        with mock.patch.object(self.gate, "FLY_SHARD_OUTPUT_MAX_BYTES", 64):
            bounded = self.gate._bounded_output_tail("h" * 100 + "TAIL")
        self.assertLessEqual(len(bounded), 64)
        self.assertTrue(bounded.startswith(b"[... 40 leading output bytes omitted ...]"))
        self.assertTrue(bounded.endswith(b"TAIL"))

    def test_offloaded_gate_keeps_complete_shard_output_and_resolves_every_failure(self):
        from agentos.runner.fly_gate import (
            OUTPUT_CHANNEL_UPLOAD, FlyGateConfig, FlyGateResult, ShardVerdict)
        gate = load_test_gate()
        ids = [f"tests.alpha.AlphaCase.test_{n}" for n in range(3)]
        output = "".join(f"FAIL: test_{n} ({ids[n]})\nTraceback:\nAssertionError: red {n}\n\n"
                         for n in range(3)) + "Ran 3 tests\nFAILED (failures=3)\n"
        remote = ShardVerdict(shard=1, modules=("alpha",), passed=False, source="fly",
                              evidence=tuple(ids), output=output, output_channel=OUTPUT_CHANNEL_UPLOAD)
        local = ShardVerdict(shard=2, modules=("test_gate",), passed=True, source="local_macos",
                             output="...\nOK\n")
        result = FlyGateResult(passed=False, verdicts=[remote, local])
        config = FlyGateConfig("a" * 40, "registry/image@sha256:" + "b" * 64, "app", "sjc")
        with tempfile.TemporaryDirectory() as directory, \
                mock.patch("sys.stderr", io.StringIO()), mock.patch("sys.stdout", io.StringIO()):
            path = Path(directory) / f"{config.candidate}.verdict.json"
            shards = Path(directory) / f"{config.candidate}.shards"
            shards.mkdir()
            (shards / "9.log").write_text("stale")
            for private_ip, expected in (("2001:db8::7", "2001:db8::7"), ("", None)):
                with mock.patch("agentos.runner.fly_gate.run_fly_gate", return_value=result), \
                        mock.patch("agentos.runner.fly_gate.FlyCliTransport") as transport, \
                        mock.patch.dict(os.environ, {"FLY_PRIVATE_IP": private_ip}), \
                        mock.patch("agentos.runner.fly_gate.ShardOutputReceiver") as receiver:
                    receiver.return_value.__enter__.return_value = receiver.return_value
                    self.assertEqual(gate._run_offloaded_gate(config=config, token="", shards=[["alpha"]],
                                                              python="unused", verdict_path=path), 1)
                passed = transport.call_args.kwargs["output_receiver"]
                if expected is None:
                    self.assertIsNone(passed)
                    receiver.assert_not_called()
                else:
                    receiver.assert_called_once_with(expected)
                    self.assertIs(passed, receiver.return_value)
                    receiver.return_value.__exit__.assert_called_once()
            recorded = json.loads(path.read_text())
            self.assertFalse((shards / "9.log").exists())
            self.assertEqual(sorted(p.name for p in shards.glob("*.log")), ["1.log", "2.log"])
            self.assertEqual((shards / "1.log").read_text(), output)
            rows = {row["test"]: row for row in recorded["failures"]}
            self.assertEqual(set(rows), set(ids))
            for n, test in enumerate(ids):
                self.assertIn(f"AssertionError: red {n}", rows[test]["evidence"])
                self.assertNotIn("aggregate failure", rows[test]["evidence"])
            status = {row["shard"]: row for row in recorded["shard_status"]}
            self.assertEqual(status[1]["output_channel"], OUTPUT_CHANNEL_UPLOAD)
            self.assertEqual(status[1]["output_artifact"], str((shards / "1.log").resolve()))
            self.assertEqual(status[2]["output_channel"], "machine_log")
            self.assertEqual(status[2]["output_artifact"], str((shards / "2.log").resolve()))

    def test_many_short_lines_cannot_hide_the_failure_report(self):
        verdict = SimpleNamespace(
            output="noise\n" * 1000, passed=False,
            evidence=("tests.test_example.Case.test_failure",),
            timing=self.gate.unknown_timing())
        stdout = io.StringIO()
        with mock.patch.object(
                self.gate, "_execute_module_group", return_value=verdict), \
                mock.patch("sys.stdout", stdout):
            self.assertEqual(self.gate.run_fly_worker(modules=["test_example"]), 1)
        lines = stdout.getvalue().splitlines()
        self.assertTrue(lines[0].startswith(self.gate.FLY_REPORT_PREFIX))
        self.assertEqual(lines[0], lines[-1])
        self.assertLessEqual(len(lines), self.gate.FLY_DIAGNOSTIC_OUTPUT_LINES + 2)
        self.assertIn("tests.test_example.Case.test_failure", lines[0])

    def test_fly_worker_retains_first_assertion_before_later_thread_noise(self):
        identity = "tests.test_example.Case.test_failure"
        failure = ("FAIL: test_failure (" + identity + ")\nTraceback (most recent call last):\n"
                   "  fixture.py, line 7, in test_failure\nAssertionError: actual binding differs\n"
                   "Ran 1 test in 1s\nFAILED (failures=1)\n")
        verdict = SimpleNamespace(output=failure + "thread cleanup noise\n" * 2000,
            passed=False, evidence=(identity,), timing=self.gate.unknown_timing())
        stdout = io.StringIO()
        with mock.patch.object(self.gate, "_execute_module_group", return_value=verdict), \
                mock.patch("sys.stdout", stdout):
            self.assertEqual(self.gate.run_fly_worker(modules=["test_example"]), 1)
        lines = stdout.getvalue().splitlines()
        self.assertEqual(lines[0], lines[-1])
        self.assertIn("AssertionError: actual binding differs", stdout.getvalue())
        self.assertNotIn("thread cleanup noise", stdout.getvalue())
        self.assertEqual(json.loads(lines[-1].split("=", 1)[1])["evidence"], [identity])
        self.assertLessEqual(len(lines), self.gate.FLY_DIAGNOSTIC_OUTPUT_LINES + 2)
        oversized = failure.replace("  fixture.py", "frame\n" * 1000 + "  fixture.py")
        clipped = self.gate._first_failure_diagnostic(oversized, ["test_example"])
        self.assertTrue(clipped.startswith("FAIL: test_failure"))
        self.assertIn("AssertionError: actual binding differs", clipped)
        self.assertLessEqual(len(clipped), self.gate.FLY_DIAGNOSTIC_OUTPUT_CHARS)
        self.assertLessEqual(len(clipped.splitlines()), self.gate.FLY_DIAGNOSTIC_OUTPUT_LINES)
        self.assertIsNone(self.gate._first_failure_diagnostic(failure, ["test_unrelated"]))


class GateManifestParityTests(unittest.TestCase):
    """tests/gate_manifest.json is the sole runtime authority for gate
    lanes and hermetic modules (PR642 WP:2.1c-b). load_gate_registry()
    reads and validates it at call time, and run_gate() consumes its
    canonical_lanes for real shard partitioning unless a caller overrides
    via `lane_map`. These tests prove both that the live registry matches
    the committed manifest AND that a run's partitioning is genuinely
    derived from the manifest file, plus that a missing manifest fails
    closed instead of silently substituting anything else."""

    def setUp(self):
        self.gate = load_test_gate()
        self.manifest = json.loads(GATE_MANIFEST.read_text(encoding="utf-8"))

    def test_load_gate_registry_reads_the_real_manifest_by_default(self):
        registry = self.gate.load_gate_registry()
        self.assertEqual(
            registry.canonical_lanes,
            tuple(tuple(lane) for lane in self.manifest["canonical_lanes"]))
        self.assertEqual(
            registry.hermetic_modules,
            tuple(self.manifest["hermetic_modules"]))

    def test_load_gate_registry_fails_closed_when_manifest_absent(self):
        with tempfile.TemporaryDirectory() as directory:
            missing = Path(directory) / "gate_manifest.json"
            with self.assertRaisesRegex(RuntimeError, "gate manifest missing"):
                self.gate.load_gate_registry(missing)

    def test_load_gate_registry_rejects_a_malformed_manifest(self):
        with tempfile.TemporaryDirectory() as directory:
            manifest_path = Path(directory) / "gate_manifest.json"
            manifest_path.write_text(json.dumps({"canonical_lanes": "nope"}))
            with self.assertRaisesRegex(RuntimeError, "malformed gate manifest"):
                self.gate.load_gate_registry(manifest_path)

    def test_run_partitioning_is_genuinely_derived_from_the_manifest_file(
            self):
        # A manifest naming modules the committed tests/gate_manifest.json
        # does NOT contain. If run_gate() ignored the given manifest_path
        # here, partition_modules would raise "add discovered modules" and
        # the run would fail closed (result 1). It instead succeeds using
        # exactly this manifest's lane layout, proving gate execution is
        # actually driven by the manifest file passed in at runtime.
        altered = {
            "canonical_lanes": (
                [["test_a", "test_b"]] + [[]] * (self.gate.SHARD_COUNT - 1)),
            "hermetic_modules": ["test_a"],
        }
        with tempfile.TemporaryDirectory() as directory:
            manifest_path = Path(directory) / "gate_manifest.json"
            manifest_path.write_text(json.dumps(altered))
            popen, processes = _padded_popen(
                [{"returncode": 0}, {"returncode": 0}], self.gate.SHARD_COUNT)
            stdout, stderr = io.StringIO(), io.StringIO()
            with mock.patch("sys.stdout", stdout), \
                    mock.patch("sys.stderr", stderr):
                result = self.gate.run_gate(
                    modules=["test_a", "test_b"], popen=popen,
                    manifest_path=manifest_path)
        self.assertEqual(result, 0, stderr.getvalue())
        self.assertEqual(
            processes[0].args[processes[0].args.index('--measure-worker') + 3:], ["test_a", "test_b"])
        self.assertIn("modules=2 shards=", stdout.getvalue())

    def test_partition_modules_rejects_a_lane_count_mismatch(self):
        # No tolerance, truncation, merging, or dynamic rebalancing: a lane
        # map whose top-level count differs from shard_count is a hard
        # error, never silently accepted.
        extra_lane_map = (
            tuple(tuple(lane) for lane in self.manifest["canonical_lanes"])
            + ((),))
        with self.assertRaisesRegex(
                RuntimeError, "canonical lane count does not match shard count"):
            self.gate.partition_modules(
                ["test_a"], self.gate.SHARD_COUNT, lane_map=extra_lane_map)

    def test_partition_modules_accepts_a_matching_lane_count(self):
        lane_map = tuple(
            tuple(lane) for lane in self.manifest["canonical_lanes"])
        modules = [module for lane in lane_map for module in lane]
        shards = self.gate.partition_modules(
            modules, self.gate.SHARD_COUNT, lane_map=lane_map)
        self.assertEqual(len(shards), self.gate.SHARD_COUNT)


if __name__ == "__main__":
    unittest.main()


class MeasurementTests(unittest.TestCase):
    def test_inventory_declaring_class_survives_decorators_and_loader_errors(self):
        import sys
        import types
        import tests
        gate = load_test_gate()
        module = types.ModuleType('tests.disposable_origins')
        exec('''
import unittest
from functools import wraps
def opaque(method):
    def wrapper(self):
        raise AssertionError('inventory must not execute')
    return wrapper
def transparent(method):
    @wraps(method)
    def wrapper(self):
        raise AssertionError('inventory must not execute')
    return wrapper
class BrainTest(unittest.TestCase):
    @opaque
    def test_opaque(self): pass
    @transparent
    def test_transparent(self): pass
class Child(BrainTest): pass
''', module.__dict__)
        with mock.patch.dict(sys.modules, {module.__name__: module}), \
                mock.patch.object(tests, 'disposable_origins', module, create=True):
            inventory = gate.collection_inventory(
                ['disposable_origins', 'missing_disposable_inventory'])
        self.assertTrue(inventory['loader_errors'])
        inherited = [case for case in inventory['cases']
                     if case['concrete_class'].endswith('.Child')]
        self.assertEqual(len(inherited), 2)
        for case in inherited:
            name = case['test_id'].rsplit('.', 1)[-1]
            self.assertEqual(case['method_origin'],
                             f'tests.disposable_origins.BrainTest.{name}')

    def test_fixture_order_results_and_exclusive_accounting(self):
        import sys
        import types
        gate = load_test_gate()
        fixture = """
import unittest

def mark(name):
    events.append(name)
    clock[0] += 1

def load_tests(loader, tests, pattern):
    mark('loading')
    return tests

def setUpModule():
    mark('module setup')
    unittest.addModuleCleanup(mark, 'module cleanup')
    if mode == 'module_error':
        raise RuntimeError('module setup')

def tearDownModule():
    mark('module teardown')
    if mode == 'teardown_error':
        raise RuntimeError('module teardown')

class Case(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        mark('class setup')
        cls.addClassCleanup(mark, 'class cleanup')
        if mode == 'setup_error':
            raise RuntimeError('setup error')
    @classmethod
    def tearDownClass(cls):
        mark('class teardown')
    def setUp(self):
        mark('setup')
        self.addCleanup(mark, 'test cleanup')
    def tearDown(self):
        mark('teardown')
    def test_a(self):
        mark('test a')
        if mode == 'failure':
            self.fail('assertion')
        if mode == 'interrupt':
            raise KeyboardInterrupt()
    def test_b(self):
        mark('test b')
        self.skipTest('skip')
"""
        for mode in ('green', 'failure', 'setup_error', 'module_error', 'teardown_error', 'interrupt'):
            samples = []
            for instrumented in (False, True):
                events, clock = [], [0.0]
                module = types.ModuleType('disposable_timing')
                module.__dict__.update(events=events, clock=clock, mode=mode)
                exec(fixture, module.__dict__)
                stream = io.StringIO()
                timing = gate.UnittestTiming(gate.timing_identity([], "local"), clock=lambda: clock[0])
                from contextlib import nullcontext
                with mock.patch.dict(sys.modules, {module.__name__: module}):
                    loader = unittest.TestLoader()
                    with timing.instrument(loader) if instrumented else nullcontext():
                        suite = loader.loadTestsFromNames(
                            ['disposable_timing', 'missing_disposable_module'])
                        try:
                            result = unittest.TextTestRunner(stream=stream).run(suite)
                            summary = (result.testsRun, len(result.failures),
                                       len(result.errors), len(result.skipped))
                            timing.complete = True
                        except KeyboardInterrupt:
                            summary = 'interrupted'
                samples.append((events, summary, gate.re.sub(
                    r'Ran (\d+) tests? in [0-9.]+s', r'Ran \1 tests in TIME', stream.getvalue())))
                if instrumented:
                    snapshot = timing.snapshot()
                    self.assertEqual(snapshot['complete'], mode != 'interrupt')
                    self.assertEqual(snapshot['elapsed_seconds'], sum(
                        row['loading_seconds'] + row['execution_seconds']
                        for row in snapshot['modules']) + snapshot['overhead_seconds'])
                    row = next(row for row in snapshot['modules']
                               if row['module'] == 'disposable_timing')
                    self.assertEqual(row['loading_seconds'], 1)
                    self.assertEqual(row['execution_seconds'], len(events) - 1)
            self.assertEqual(samples[0], samples[1], mode)

    def test_inventory_retains_imported_brain_and_inherited_cases(self):
        import sys
        import types
        gate = load_test_gate()
        base = types.ModuleType('tests.disposable_brain')
        exec("""
import unittest
class BrainTest(unittest.TestCase):
    def setUp(self):
        raise AssertionError('inventory must not execute fixtures')
    def test_brain(self):
        raise AssertionError('inventory must not execute bodies')
""", base.__dict__)
        autopilot = types.ModuleType('tests.disposable_autopilot')
        autopilot.BrainTest = base.BrainTest
        exec("""
class AutopilotTest(BrainTest):
    def setUp(self):
        pass
""", autopilot.__dict__)
        import tests
        with mock.patch.dict(sys.modules, {base.__name__: base, autopilot.__name__: autopilot}), \
                mock.patch.object(tests, 'disposable_brain', base, create=True), \
                mock.patch.object(tests, 'disposable_autopilot', autopilot, create=True):
            inventory = gate.collection_inventory(['disposable_brain', 'disposable_autopilot'])
        cases = inventory['cases']
        self.assertEqual(len(cases), 3)
        self.assertEqual(cases[2]['suspected_duplicate_of'], 0)
        self.assertIsNone(cases[1]['suspected_duplicate_of'])
        self.assertEqual(cases[0]['method_origin'], cases[1]['method_origin'])
        self.assertNotEqual(cases[0]['fixture_origins']['setUp'],
                            cases[1]['fixture_origins']['setUp'])
        # The shapes test_brain_autopilot once had, on disposable modules: a
        # base class imported into other modules, once through a second
        # import name of the same source (the lane PYTHONPATH permits both
        # test_brain and tests.test_brain), once as the same class object,
        # and subclasses that inherit the base's cases.
        source = compile("""
import unittest
class BrainTest(unittest.TestCase):
    def setUp(self):
        raise AssertionError('inventory must not execute fixtures')
    def test_brain(self):
        raise AssertionError('inventory must not execute bodies')
    def test_mission(self):
        raise AssertionError('inventory must not execute bodies')
""", '/disposable/brain_base.py', 'exec')
        packaged = types.ModuleType('tests.disposable_brain_base')
        exec(source, packaged.__dict__)
        aliased_base = types.ModuleType('disposable_brain_base')
        exec(source, aliased_base.__dict__)
        aliased = types.ModuleType('tests.disposable_aliased_autopilot')
        aliased.BrainTest = aliased_base.BrainTest
        exec("""
class AutopilotCommandTest(BrainTest):
    def test_own(self):
        pass
class RepositoryCommandTest(BrainTest):
    pass
""", aliased.__dict__)
        shared = types.ModuleType('tests.disposable_shared_autopilot')
        shared.BrainTest = packaged.BrainTest
        modules = {module.__name__: module for module in (packaged, aliased_base, aliased, shared)}
        names = ['disposable_brain_base', 'disposable_aliased_autopilot', 'disposable_shared_autopilot']
        with mock.patch.dict(sys.modules, modules), \
                mock.patch.object(tests, 'disposable_brain_base', packaged, create=True), \
                mock.patch.object(tests, 'disposable_aliased_autopilot', aliased, create=True), \
                mock.patch.object(tests, 'disposable_shared_autopilot', shared, create=True):
            actual = gate.collection_inventory(names)
        self.assertFalse(actual['loader_errors'])
        inherited_names = unittest.TestLoader().getTestCaseNames(packaged.BrainTest)
        for collecting, imported, kind in (
                ('disposable_aliased_autopilot', aliased_base.BrainTest, 'suspected_import_alias_of'),
                ('disposable_shared_autopilot', packaged.BrainTest, 'suspected_duplicate_of')):
            base_name = f'{imported.__module__}.{imported.__qualname__}'
            imported_cases = [case for case in actual['cases']
                              if case['collecting_module'] == collecting
                              and case['concrete_class'] == base_name]
            self.assertEqual(len(imported_cases), len(inherited_names), collecting)
            other = ({'suspected_import_alias_of', 'suspected_duplicate_of'} - {kind}).pop()
            for case in imported_cases:
                # An import alias is a separate concrete class, not a repeated object.
                self.assertIsNotNone(case[kind], collecting)
                self.assertIsNone(case[other], collecting)
        base_name = f'{aliased_base.BrainTest.__module__}.{aliased_base.BrainTest.__qualname__}'
        for subclass in (aliased.AutopilotCommandTest, aliased.RepositoryCommandTest):
            concrete = f'{subclass.__module__}.{subclass.__qualname__}'
            inherited = [case for case in actual['cases']
                         if case['concrete_class'] == concrete
                         and case['test_id'].rsplit('.', 1)[-1] in inherited_names
                         and case['test_id'].rsplit('.', 1)[-1] not in subclass.__dict__]
            self.assertEqual(len(inherited), len(inherited_names), concrete)
            for case in inherited:
                method = case['test_id'].rsplit('.', 1)[-1]
                self.assertEqual(case['method_origin'], f'{base_name}.{method}')
                self.assertNotEqual(case['concrete_class'], base_name)
                self.assertIn(base_name, case['inheritance'])
                self.assertIsNone(case['suspected_duplicate_of'])
                self.assertIsNone(case['suspected_import_alias_of'])

    def test_process_exit_and_progress_match_unittest(self):
        import os
        import shutil
        import sys
        gate = load_test_gate()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in ('tools', 'tests', 'agentos/runner'):
                (root / name).mkdir(parents=True)
            (root / 'tests/__init__.py').touch()
            for name in ('tools/test_gate.py', 'agentos/runner/fly_gate.py'):
                shutil.copyfile(ROOT / name, root / name)
            (root / 'repository_helper.py').write_text('VALUE = 42\n')
            (root / 'tests/local_helper.py').write_text('VALUE = 42\n')
            (root / 'tests/bare_sibling_helper.py').write_text('VALUE = 7\n')
            bodies = {
                'test_disposable': 'import unittest\nclass Case(unittest.TestCase):\n'
                    ' def test_failure(self): self.fail("failure")\n',
                'test_imports': 'import unittest, repository_helper\n'
                    'from tests.local_helper import VALUE\nclass Case(unittest.TestCase):\n'
                    ' def test_import(self): self.assertEqual(repository_helper.VALUE, VALUE)\n',
                # A same-directory sibling imported bare (no "tests." prefix), the
                # actual pattern several real suites use (e.g. test_recovery.py
                # importing test_service_loop). This resolves only when the
                # tests/ directory itself is on sys.path, independent of any
                # ambient PYTHONPATH the caller may or may not have repaired.
                'test_bare_sibling_import': 'import unittest\n'
                    'from bare_sibling_helper import VALUE\nclass Case(unittest.TestCase):\n'
                    ' def test_bare_import(self): self.assertEqual(VALUE, 7)\n',
                'test_empty': '',
                'test_no_bytecode': 'import unittest\nimport sys\nfrom pathlib import Path\n'
                    'from tests import bare_sibling_helper\nclass Case(unittest.TestCase):\n'
                    ' def test_import_is_read_only(self):\n'
                    '  self.assertTrue(sys.dont_write_bytecode)\n'
                    '  self.assertFalse(list((Path(__file__).parent / "__pycache__").glob("bare_sibling_helper*.pyc")))\n',
                'test_no_cases': 'import unittest\ndef load_tests(loader, tests, pattern):\n'
                    ' return unittest.TestSuite()\n',
                'test_interrupt': 'import unittest\nclass Case(unittest.TestCase):\n'
                    ' def test_interrupt(self): raise KeyboardInterrupt()\n',
            }
            for module, body in bodies.items():
                (root / f'tests/{module}.py').write_text(body)
            env = dict(os.environ)
            env.pop('PYTHONPATH', None)
            env['PYTHONSAFEPATH'] = '1'
            # The plain unittest baseline needs the fixture root explicitly
            # when safe-path mode omits cwd. The measured worker must still
            # resolve both root and bare sibling imports without PYTHONPATH.
            baseline_env = {**env, 'PYTHONPATH': str(root)}
            for module in (*bodies, 'test_missing'):
                with self.subTest(module=module):
                    baseline = subprocess.run([sys.executable, '-B', '-m', 'unittest',
                        f'tests/{module}.py'], cwd=root, env=baseline_env, capture_output=True, text=True)
                    timing_path = root / 'timing.json'
                    with mock.patch.object(gate, '__file__', str(root / 'tools/test_gate.py')):
                        command = gate._measurement_command(sys.executable, timing_path, 'local', [module])
                    measured = subprocess.run(command, cwd=root, env=env, capture_output=True, text=True)
                    if module == 'test_bare_sibling_import':
                        # The plain "python -m unittest tests/x.py" baseline never
                        # put tests/ itself on sys.path, so a same-directory bare
                        # import genuinely fails there without PYTHONPATH; that is
                        # not a regression to match. The measured worker resolves
                        # it unaided, by design, without any ambient PYTHONPATH.
                        self.assertNotEqual(baseline.returncode, 0)
                        self.assertEqual(measured.returncode, 0, measured.stderr)
                    else:
                        self.assertEqual(measured.returncode, baseline.returncode, measured.stderr)
                        self.assertEqual(measured.stdout, baseline.stdout)
                        self.assertEqual(gate._failing_test_ids(measured.stderr),
                                         gate._failing_test_ids(baseline.stderr))
                    if module in ('test_empty', 'test_no_cases'):
                        self.assertEqual(baseline.returncode, 5)
                        self.assertEqual(measured.returncode, 5)
                    if module in ('test_imports', 'test_bare_sibling_import'):
                        self.assertEqual(measured.returncode, 0, measured.stderr)
                    sample = json.loads(timing_path.read_text())
                    self.assertFalse(sample['complete'])  # disposable checkout has no Git identity
                    if module == 'test_interrupt':
                        self.assertEqual(sample['reason'], 'interrupted')
            self.assertFalse(gate._read_measurement(root / 'absent', [], 'local')['complete'])

    def test_instrumentation_is_local_and_optional_hooks_are_not_required(self):
        gate = load_test_gate()
        events = []
        class Case(unittest.TestCase):
            def test_case(self):
                events.append('body')
        class OpaqueSuite(unittest.TestSuite):
            _handleModuleTearDown = None
            def run(self, result, debug=False):
                events.append('custom suite')
                return self._tests[0](result)
        class Loader(unittest.TestLoader):
            def loadTestsFromName(self, name, module=None):
                return OpaqueSuite([Case('test_case')])
        loader, unrelated = Loader(), Loader()
        original = unittest.TestCase.run
        timing = gate.UnittestTiming(gate.timing_identity([], 'local'))
        with timing.instrument(loader):
            self.assertIs(unittest.TestCase.run, original)
            self.assertNotIn('loadTestsFromName', unrelated.__dict__)
            suite = loader.loadTestsFromNames(['disposable'])
            result = unittest.TextTestRunner(stream=io.StringIO()).run(suite)
            timing.complete = True
        self.assertEqual(events, ['custom suite', 'body'])
        self.assertTrue(result.wasSuccessful())
        self.assertFalse(timing.snapshot()['complete'])
        self.assertEqual(timing.snapshot()['reason'], 'limited_instrumentation')
        self.assertNotIn('loadTestsFromName', loader.__dict__)

    def test_timing_write_failure_cannot_replace_unittest_exit(self):
        gate = load_test_gate()
        stderr = io.StringIO()
        with tempfile.TemporaryDirectory() as directory, mock.patch('sys.stderr', stderr):
            with self.assertRaises(SystemExit) as raised:
                gate.measured_unittest(directory, 'local', ['absent_disposable_module'])
        self.assertEqual(raised.exception.code, 1)
        self.assertEqual(len(gate._failing_test_ids(stderr.getvalue())), 1)
        self.assertIn('absent_disposable_module', stderr.getvalue())

    def test_nested_error_is_not_failure_evidence_in_either_gate_path(self):
        from agentos.runner.fly_gate import FlyGateConfig, FlyGateResult
        from tests.test_release_gate import RunnerTest
        gate = load_test_gate()
        class GenuineFailure(unittest.TestCase):
            def test_red(self):
                self.fail('genuine outer failure')
        GenuineFailure.__qualname__ = 'GenuineFailure'
        outer = io.StringIO()
        suite = unittest.TestSuite([
            MeasurementTests('test_timing_write_failure_cannot_replace_unittest_exit'),
            RunnerTest('test_unrelated_broken_fixture_is_excluded_but_required_failure_is_retained'),
            RunnerTest('test_runner_verdict_is_accepted_by_existing_deploy_reader'),
            GenuineFailure('test_red')])
        with mock.patch('sys.stderr', outer), mock.patch('sys.stdout', outer):
            result = unittest.TextTestRunner(stream=outer, verbosity=2).run(suite)
        self.assertEqual(len(result.failures), 1)
        self.assertEqual(result.errors, [])
        expected = [GenuineFailure('test_red').id()]
        output = outer.getvalue()
        self.assertNotIn('absent_disposable_module', output)
        self.assertEqual(gate._failing_test_ids(output), expected)
        lanes = (('test_gate',),) + ((),) * 9
        with tempfile.TemporaryDirectory() as directory, \
                mock.patch('sys.stderr', io.StringIO()), mock.patch('sys.stdout', io.StringIO()):
            canonical_path = Path(directory) / 'canonical.json'
            offloaded_path = Path(directory) / 'offloaded.json'
            popen, _ = _padded_popen([{'returncode': 1, 'output': output}], 10)
            self.assertEqual(gate.run_gate(modules=['test_gate'], lane_map=lanes,
                popen=popen, verdict_path=canonical_path), 1)
            with mock.patch.object(gate.subprocess, 'run', return_value=
                    subprocess.CompletedProcess([], 1, '', output)), \
                    mock.patch.object(gate, '_read_measurement', return_value=gate.unknown_timing()):
                worker = gate._execute_module_group(('test_gate',), python='unused',
                    shard=1, source='local_macos')
            remote_result = FlyGateResult(passed=False, verdicts=[worker])
            config = FlyGateConfig('a' * 40, 'registry/image@sha256:' + 'b' * 64, 'app', 'sjc')
            with mock.patch('agentos.runner.fly_gate.run_fly_gate', return_value=remote_result), \
                    mock.patch('agentos.runner.fly_gate.MACOS_RESULTS_ADVISORY', False), \
                    mock.patch('agentos.runner.fly_gate.FlyCliTransport'):
                self.assertEqual(gate._run_offloaded_gate(config=config, token='', shards=lanes,
                    python='unused', verdict_path=offloaded_path), 1)
            for path in (canonical_path, offloaded_path):
                self.assertEqual(json.loads(path.read_text())['failing_tests'], expected)

    def test_module_for_test_recognizes_fixture_error_forms(self):
        gate = load_test_gate()
        modules = ['alpha', 'beta']
        self.assertEqual(gate._module_for_test('tests.beta', modules), 'beta')
        self.assertEqual(
            gate._module_for_test('tests.beta.SomeClass', modules), 'beta')
        self.assertEqual(
            gate._module_for_test('tests.alpha.SomeClass.test_x', modules), 'alpha')
        self.assertIsNone(gate._module_for_test('tests.gamma', modules))

    def _offloaded_verdict_for_evidence(self, evidence, output=""):
        """Run _run_offloaded_gate over one red ('alpha', 'beta') group and
        return its recorded verdict dict."""
        from agentos.runner.fly_gate import FlyGateConfig, FlyGateResult, ShardVerdict
        gate = load_test_gate()
        verdict = ShardVerdict(
            shard=1, modules=('alpha', 'beta'), passed=False, source='fly',
            evidence=evidence, output=output)
        remote_result = FlyGateResult(passed=False, verdicts=[verdict])
        config = FlyGateConfig('a' * 40, 'registry/image@sha256:' + 'b' * 64, 'app', 'sjc')
        with tempfile.TemporaryDirectory() as directory, \
                mock.patch('sys.stderr', io.StringIO()), mock.patch('sys.stdout', io.StringIO()):
            path = Path(directory) / 'offloaded.json'
            with mock.patch('agentos.runner.fly_gate.run_fly_gate', return_value=remote_result), \
                    mock.patch('agentos.runner.fly_gate.FlyCliTransport'):
                self.assertEqual(gate._run_offloaded_gate(
                    config=config, token='', shards=(('alpha', 'beta'),) + ((),) * 9,
                    python='unused', verdict_path=path), 1)
            return json.loads(path.read_text())

    def test_offloaded_gate_retains_exact_child_traceback(self):
        identity = "tests.alpha.AlphaCase.test_assert"
        output = f"ERROR: test_assert ({identity})\nTraceback:\nValueError: real child failure\nRan 1 test\n"
        prefix = ("\x1b[2m2026-10-03T06:54:45Z\x1b[0m app[00000000000008] "
                  "\x1b[32mlax\x1b[0m [\x1b[34minfo\x1b[0m]")
        for framed in (output, "".join(prefix + line for line in output.splitlines(keepends=True))):
            with self.subTest(framed=framed != output):
                recorded = self._offloaded_verdict_for_evidence((identity,), framed)
                row = recorded["failures"][0]
                self.assertEqual(row["test"], identity)
                self.assertEqual(row["module"], "alpha")
                self.assertIn("ValueError: real child failure", row["evidence"])
                self.assertNotIn("app[", row["evidence"])

    def test_offloaded_gate_attributes_mixed_group_fixture_errors_by_module(self):
        # A real red execution group where one module's own test failed an
        # assertion and a sibling module's setUpModule raised: both must be
        # implicated, and the fixture-error row must name its own module
        # (beta), never an arbitrary first module from an unrelated group.
        recorded = self._offloaded_verdict_for_evidence(
            ('tests.alpha.AlphaCase.test_assert', 'tests.beta'))
        self.assertEqual(recorded['failed_modules'], ['alpha', 'beta'])
        rows = {row['test']: row for row in recorded['failures']}
        self.assertEqual(rows['tests.alpha.AlphaCase.test_assert']['module'], 'alpha')
        self.assertEqual(rows['tests.beta']['module'], 'beta')
        for row in recorded['failures']:
            self.assertTrue(row['module'])
            self.assertTrue(row['test'])
            self.assertTrue(row['evidence'])

    def test_offloaded_gate_conservatively_implicates_unresolved_evidence(self):
        """Other fixture-error forms and unrecognized ids stay conservative.

        setUpClass/tearDownClass ids already resolve via the dotted-class
        prefix. An id this parser cannot place in either module at all must
        implicate the whole group rather than default to its first module.
        """
        recorded = self._offloaded_verdict_for_evidence((
            'tests.alpha.AlphaCase.setUpClass',
            'tests.beta.BetaCase.tearDownClass',
            'a completely unrecognized diagnostic line',
        ))
        # One id in the group is unresolved: both modules stay implicated
        # even though the other two ids each matched their own module.
        self.assertEqual(recorded['failed_modules'], ['alpha', 'beta'])
        rows = {row['test']: row for row in recorded['failures']}
        self.assertEqual(
            rows['tests.alpha.AlphaCase.setUpClass']['module'], 'alpha')
        self.assertEqual(
            rows['tests.beta.BetaCase.tearDownClass']['module'], 'beta')
        unresolved = rows['a completely unrecognized diagnostic line']['module']
        self.assertIn('alpha', unresolved)
        self.assertIn('beta', unresolved)
        for row in recorded['failures']:
            self.assertTrue(row['module'])
            self.assertTrue(row['test'])
            self.assertTrue(row['evidence'])


class FlyTimingWorkerTests(unittest.TestCase):
    def test_no_case_child_exit_stays_red_through_worker_and_machine_recovery(self):
        from agentos.runner.fly_gate import FlyCliTransport, dispatch_plan
        from tests.test_fly_gate_unit import config
        import io
        from unittest import mock
        from tools import test_gate as gate
        from agentos.runner.fly_gate import _remote_verdict
        # unittest's no-case exit 5 is retained on the child verdict, while the
        # Machine wrapper maps it to its established failing-shard exit 1.
        with mock.patch.object(gate.subprocess, 'run', return_value=
                gate.subprocess.CompletedProcess([], 5, '', 'Ran 0 tests in 0.000s\n')), \
                mock.patch.object(gate, '_read_measurement', return_value=gate.unknown_timing()):
            worker = gate._execute_module_group(('test_empty',), python='unused',
                                                shard=1, source='fly')
        self.assertEqual(worker.exit_code, 5)
        self.assertFalse(worker.passed)
        output = io.StringIO()
        with mock.patch.object(gate, '_execute_module_group', return_value=worker), \
                mock.patch('sys.stdout', output):
            wrapper_exit = gate.run_fly_worker(modules=['test_empty'])
        self.assertEqual(wrapper_exit, 1)
        dispatch = dispatch_plan(config(), [['test_empty']])[0][0]
        parser = FlyCliTransport(app='app', region='sjc', token='secret')
        parser._output['machine'] = output.getvalue()
        structured = _remote_verdict(dispatch, parser.report('machine'), '', '')
        self.assertFalse(structured.passed)

        def http(*args):
            return 200, json.dumps({'state': 'stopped', 'events': [
                {'type': 'exit', 'request': {'exit_event': {'exit_code': wrapper_exit}}}]})
        recovery = FlyCliTransport(app='app', region='sjc', token='secret',
            http=http, poll_seconds=0, run=lambda *a, **k:
                gate.subprocess.CompletedProcess([], 0, 'logs unavailable', ''))
        recovery.stream('machine')
        recovered = _remote_verdict(dispatch, recovery.report('machine'), '', '')
        self.assertFalse(recovered.passed)
        self.assertFalse(recovered.timing['complete'])
        self.assertIsNone(recovered.timing['elapsed_seconds'])

    def test_worker_parser_receipt_and_aggregate_round_trip(self):
        from agentos.runner.fly_gate import FlyCliTransport, FlyGateConfig, ShardVerdict, run_fly_gate
        from tests.test_fly_gate_unit import CANDIDATE, IMAGE, FakeTransport, timing_sample
        import io
        import tempfile
        from pathlib import Path
        from unittest import mock
        from tools import test_gate as gate
        sample = timing_sample(['test_linux'])
        bound = FlyGateConfig(CANDIDATE, IMAGE, 'app', 'sjc', 'c' * 40, 'd' * 64)
        def process(argv, **kwargs):
            Path(argv[argv.index('--measure-worker') + 1]).write_text(json.dumps(sample))
            return gate.subprocess.CompletedProcess(argv, 0, 'worker progress', '')
        with mock.patch.object(gate.subprocess, 'run', process), \
                mock.patch.object(gate, 'timing_identity', return_value=sample['identity']):
            worker = gate._execute_module_group(('test_linux',), python='python',
                                               shard=1, source='fly')
        self.assertEqual(worker.timing, sample)
        output = io.StringIO()
        with mock.patch.object(gate, '_execute_module_group', return_value=worker), mock.patch('sys.stdout', output):
            self.assertEqual(gate.run_fly_worker(modules=['test_linux']), 0)
        parser = FlyCliTransport(app='app', region='sjc', token='secret')
        parser._output['machine-1'] = output.getvalue()
        transport = FakeTransport()
        transport.report = parser.report
        local_sample = timing_sample(['test_sandbox'], 'local_macos', 'darwin')
        def local(request):
            return ShardVerdict(request.shard, request.modules, True,
                                'local_macos', timing=local_sample)
        result = run_fly_gate(bound, [['test_linux', 'test_sandbox']],
            transport=transport, local_execute=local, secret='secret')
        receipt = result.receipt(CANDIDATE)
        remote = next(item for item in receipt['verdicts'] if item['source'] == 'fly')
        self.assertEqual(remote['timing'], sample)
        self.assertEqual(next(item['timing'] for item in receipt['verdicts']
                              if item['source'] == 'local_macos'), local_sample)
        self.assertEqual(len({item['group_id'] for item in receipt['verdicts']}), 2)
        self.assertEqual(result.attempts[0]['timing'], sample)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'verdict.json'
            with mock.patch('agentos.runner.fly_gate.FlyCliTransport', return_value=transport):
                self.assertEqual(gate._run_offloaded_gate(config=bound, token='secret',
                    shards=[['test_linux']], python='unused', verdict_path=path), 0)
            aggregate = json.loads(path.read_text())
            detail = json.loads(Path(aggregate['timing']['artifact']).read_text())
            self.assertEqual(detail['groups'][0]['timing'], sample)
            self.assertNotIn('timing', aggregate['shard_status'][0])


class CommandProofOffloadTests(unittest.TestCase):
    """Command proofs on Fly gate Machines, one proof per Machine.

    Synthetic proof workers and fake transports only: no network, Fly
    credential, Machine, or database is ever used.
    """

    WORK = "tools/postgres_work_query_proof.py"
    SERVICE = "tools/postgres_service_proof.py"
    ROWS = "tools/postgres_operator_rows_proof.py"

    def setUp(self):
        from tools import release_gate, test_gate
        self.gate, self.release = test_gate, release_gate
        self.enterContext(mock.patch.object(test_gate, "repair_root_only_bytecode", return_value=[]))
        self.enterContext(mock.patch.dict(os.environ, {"FLY_PRIVATE_IP": ""}))
        self.enterContext(mock.patch("sys.stdout", new_callable=io.StringIO))
        self.enterContext(mock.patch("sys.stderr", new_callable=io.StringIO))

    def config(self, *names):
        from tests.test_fly_gate_unit import CANDIDATE, IMAGE
        return fly_gate.FlyGateConfig(CANDIDATE, IMAGE, "app", "sjc", "c" * 40, "d" * 64,
            proof_budgets={name: self.release.item_budget([name]) for name in names})

    def worker(self, name, budget, row):
        """Run the real Machine worker and release worker over a synthetic proof run."""
        calls = []
        def synthetic(checks, seconds, *args, **kwargs):
            calls.append((checks, seconds))
            return {"checks": checks, "tests_run": 1, "duration_seconds": 2.0, **row}
        def sealed_child(argv, **kwargs):
            output = io.StringIO()
            with mock.patch("sys.stdout", output):
                code = self.gate.main(argv[argv.index("--release-worker"):])
            return subprocess.CompletedProcess(argv, code, output.getvalue(), "")
        output = io.StringIO()
        with mock.patch.object(self.release, "isolated_check", side_effect=synthetic), \
                mock.patch.object(self.gate.subprocess, "run", side_effect=sealed_child), \
                mock.patch("sys.stdout", output):
            code = self.gate.run_fly_worker(modules=[name], bounded_release=True, budget_seconds=budget)
        return code, output.getvalue(), calls

    def transport(self, outputs, **faults):
        """A fake transport whose Machines print the given worker outputs."""
        from tests.test_fly_gate_unit import FakeTransport
        parser = fly_gate.FlyCliTransport(app="app", region="sjc", token="secret")
        class Transport(FakeTransport):
            live, peak, names = 0, 0, {}
            def create(self, dispatch):
                machine = super().create(dispatch)
                self.names[machine] = dispatch
                Transport.live += 1
                Transport.peak = max(Transport.peak, Transport.live)
                return machine
            def stream(self, machine_id):
                if faults.get("interrupt") == machine_id:
                    raise KeyboardInterrupt("gate cancelled")
                return outputs[self.names[machine_id].modules[0]]
            def report(self, machine_id):
                parser._output[machine_id] = self.stream(machine_id)
                return parser.report(machine_id)
            def cleanup(self, machine_id):
                Transport.live -= 1
                super().cleanup(machine_id)
        return Transport(fail_stage=faults.get("fail_stage"))

    def red_row(self):
        return {"exit_code": 1, "classification": "unknown", "incomplete": False, "cleanup_errors": [],
                "failures": [{"test": self.WORK, "classification": "unknown",
                              "detail": "Traceback (most recent call last):\nAssertionError: work rows differ"}]}

    def test_worker_carries_each_dispatched_budget_to_the_proof_and_back(self):
        for name, budget in ((self.WORK, 300), (self.SERVICE, 600), (self.ROWS, 1500)):
            with self.subTest(name=name):
                self.assertEqual(self.release.item_budget([name]), budget)
                [dispatch], _ = fly_gate.dispatch_plan(self.config(name), [[name]])
                self.assertEqual(dispatch.budget_seconds, budget)
                self.assertEqual(dispatch.machine_config["init"]["cmd"][-2:], ["--release-budget", str(budget)])
                code, output, calls = self.worker(name, budget, {"exit_code": 0, "classification": "passed",
                                                                 "incomplete": False, "failures": []})
                self.assertEqual((code, calls), (0, [([name], budget)]))
                report = json.loads(output.splitlines()[-1].split("=", 1)[1])
                self.assertEqual(report["proofs"][0]["budget_seconds"], budget)
                verdict = fly_gate._remote_verdict(dispatch, report, output, "")
                self.assertEqual(verdict.proofs[0]["checks"], [name])
        # The CLI derives every proof's budget from the release gate's own table.
        with mock.patch.dict(os.environ, {"FLY_API_TOKEN": "fixture"}), \
                mock.patch.object(self.gate, "_run_offloaded_gate", return_value=0) as dispatch, \
                mock.patch("tools.mac_gate.load_config", return_value=None):
            self.assertEqual(self.gate.main([
                *(item for name in (self.WORK, self.SERVICE, self.ROWS) for item in ("--release-check", name)),
                "--fly-candidate", "a" * 40, "--fly-image", "registry.fly.io/x@sha256:" + "b" * 64,
                "--fly-app", "app", "--fly-region", "sjc"]), 0)
        self.assertEqual(dict(dispatch.call_args.kwargs["config"].proof_budgets),
                         {self.WORK: 300, self.SERVICE: 600, self.ROWS: 1500})

    def test_packed_proofs_share_one_machine_each_with_its_own_budget(self):
        names = [self.WORK, self.SERVICE, self.ROWS]
        [dispatch], _ = fly_gate.dispatch_plan(self.config(*names), [names])
        self.assertEqual(dispatch.budget_seconds, (300, 600, 1500))
        self.assertEqual(dispatch.machine_config["init"]["cmd"][-2:], ["--release-budget", "300,600,1500"])
        calls = []
        def synthetic(checks, seconds, *args, **kwargs):
            calls.append((checks, seconds))
            return {"checks": checks, "tests_run": 1, "duration_seconds": 2.0, "exit_code": 0,
                    "classification": "passed", "incomplete": False, "failures": []}
        def sealed_child(argv, **kwargs):
            output = io.StringIO()
            with mock.patch("sys.stdout", output):
                code = self.gate.main(argv[argv.index("--release-worker"):])
            return subprocess.CompletedProcess(argv, code, output.getvalue(), "")
        output = io.StringIO()
        with mock.patch.object(self.release, "isolated_check", side_effect=synthetic), \
                mock.patch.object(self.gate.subprocess, "run", side_effect=sealed_child), \
                mock.patch("sys.stdout", output):
            budgets = self.gate._budgets("300,600,1500", 3)
            code = self.gate.run_fly_worker(modules=names, bounded_release=True, budget_seconds=budgets)
        # One proof at a time, in order, each under exactly its own budget.
        self.assertEqual((code, calls), (0, [([self.WORK], 300), ([self.SERVICE], 600), ([self.ROWS], 1500)]))
        report = json.loads(output.getvalue().splitlines()[-1].split("=", 1)[1])
        self.assertEqual([row["budget_seconds"] for row in report["proofs"]], [300, 600, 1500])
        verdict = fly_gate._remote_verdict(dispatch, report, output.getvalue(), "")
        self.assertEqual([row["checks"] for row in verdict.proofs], [[name] for name in names])
        # A result at another proof's budget is refused.
        swapped = {**report, "proofs": [report["proofs"][1], report["proofs"][0], report["proofs"][2]]}
        with self.assertRaises(fly_gate.InfrastructureFailure):
            fly_gate._remote_verdict(dispatch, swapped, output.getvalue(), "")
        with self.assertRaises(SystemExit):
            self.gate._budgets("300,600", 3)

    def test_identity_exit_failures_diagnostics_and_artifact_round_trip_into_receipts(self):
        code, output, _ = self.worker(self.WORK, 300, self.red_row())
        self.assertEqual(code, 1)
        transport = self.transport({self.WORK: output})
        with tempfile.TemporaryDirectory() as directory:
            def offloaded_gate(argv, **kwargs):
                path = Path(argv[argv.index("--verdict-path") + 1])
                with mock.patch("agentos.runner.fly_gate.FlyCliTransport", return_value=transport):
                    result = self.gate._run_offloaded_gate(config=self.config(self.WORK), token="secret",
                        shards=[[self.WORK]], python="unused", verdict_path=path, bounded_release=True,
                        max_machines=self.release.POOL_WORKERS)
                return subprocess.CompletedProcess(argv, result)
            with mock.patch.object(self.release.subprocess, "run", side_effect=offloaded_gate):
                [row] = self.release.fly_proof_checks([self.WORK], ["--fly-image", "image"],
                                                      artifact_root=Path(directory))
            self.assertEqual((row["checks"], row["placement"], row["exit_code"], row["budget_seconds"]),
                             ([self.WORK], "fly", 1, 300))
            self.assertEqual(row["failures"][0]["test"], self.WORK)
            self.assertIn("AssertionError: work rows differ", row["failures"][0]["detail"])
            self.assertIn("AssertionError: work rows differ", Path(row["output_artifact"]).read_text())
            [status] = row["shard_status"]
            self.assertTrue(status["status"].startswith("FAIL:fly"))
            receipt = json.loads((Path(row["output_artifact"]).parents[1] / "verdict.json.timing.json").read_text())
            [attempt] = receipt["groups"]
            self.assertEqual((attempt["budget_seconds"], attempt["outcome"]), (300, "failed"))
        self.assertEqual(transport.cleaned, ["machine-1"])
        # The release verdict carries the same evidence and stays red.
        self.assertEqual(self.release.release_failures(row["checks"], row["failures"])[0]["module"], self.WORK)

    def test_red_missing_or_malformed_results_block_and_their_machine_is_cleaned(self):
        code, red, _ = self.worker(self.WORK, 300, self.red_row())
        _, green, _ = self.worker(self.WORK, 300, {"exit_code": 0, "classification": "passed",
                                                   "incomplete": False, "failures": []})
        report = json.loads(green.splitlines()[-1].split("=", 1)[1])
        def rewrite(**changes):
            line = fly_gate.FLY_REPORT_PREFIX + json.dumps({**report, **changes})
            return green + "\n" + line + "\n"
        proof = report["proofs"][0]
        cases = {"red": (red, 1), "missing": (rewrite(proofs=None), 75),
                 "wrong_budget": (rewrite(proofs=[{**proof, "budget_seconds": 1500}]), 75),
                 "other_proof": (rewrite(proofs=[{**proof, "checks": [self.ROWS]}]), 75),
                 "contradiction": (rewrite(proofs=[{**proof, "exit_code": 1}]), 75),
                 "bad_failures": (rewrite(proofs=[{**proof, "failures": "red"}]), 75)}
        for label, (output, expected) in cases.items():
            with self.subTest(label), tempfile.TemporaryDirectory() as directory:
                transport = self.transport({self.WORK: output})
                path = Path(directory) / "verdict.json"
                with mock.patch("agentos.runner.fly_gate.FlyCliTransport", return_value=transport):
                    result = self.gate._run_offloaded_gate(config=self.config(self.WORK), token="",
                        shards=[[self.WORK]], python="unused", verdict_path=path, bounded_release=True)
                verdict = json.loads(path.read_text())
                self.assertEqual(result, expected)
                self.assertFalse(verdict["passed"])
                self.assertEqual(transport.cleaned, ["machine-1"])
                if expected == 75:
                    [blocker] = verdict["infrastructure_blockers"]
                    self.assertEqual((blocker["reason"], blocker["stage"]), ("fly_shard_unavailable", "report"))
                    self.assertNotIn("proofs", verdict["shard_status"][0])

    def test_timeout_stays_an_incomplete_red_proof_and_the_machine_is_destroyed(self):
        timed_out = {"exit_code": 124, "classification": "infrastructure", "incomplete": True, "failures": []}
        code, output, calls = self.worker(self.ROWS, 1500, timed_out)
        self.assertEqual((code, calls), (1, [([self.ROWS], 1500)]))
        transport = self.transport({self.ROWS: output})
        result = fly_gate.run_fly_gate(self.config(self.ROWS), [[self.ROWS]], transport=transport,
                                       local_execute=None)
        self.assertFalse(result.passed)
        [verdict] = result.verdicts
        self.assertEqual((verdict.proofs[0]["exit_code"], verdict.proofs[0]["incomplete"],
                          verdict.proofs[0]["budget_seconds"]), (124, True, 1500))
        self.assertEqual([record.cleanup_result for record in result.reconciliations], ["destroyed"])
        # The budget is the worker's own deadline, exactly as in the local pool.
        with mock.patch.object(self.release, "isolated_check", return_value={"exit_code": 0}) as isolated:
            self.assertEqual(self.release.budgeted_check([self.ROWS], 1500),
                             {"budget_seconds": 1500, "exit_code": 0})
        isolated.assert_called_once_with([self.ROWS], 1500)

    def test_machine_window_bounds_concurrent_proofs_and_cleans_every_machine(self):
        names = sorted(self.release.fly_command_proofs(self.release.disposable_command_proofs(ROOT)))[:6]
        _, output, _ = self.worker(names[0], 300, {"exit_code": 0, "classification": "passed",
                                                   "incomplete": False, "failures": []})
        outputs = {name: output.replace(names[0], name) for name in names}
        transport = self.transport(outputs)
        result = fly_gate.run_fly_gate(self.config(*names), [[name] for name in names],
                                       transport=transport, local_execute=None, max_machines=2)
        self.assertTrue(result.passed)
        self.assertEqual(transport.peak, 2)
        self.assertEqual(len(transport.created), len(names))
        self.assertEqual(sorted(transport.cleaned), sorted(transport.created))
        self.assertEqual(sorted(item.modules[0] for item in result.verdicts), names)
        self.assertTrue(all(len(item.modules) == 1 for item in result.verdicts))

    def test_cancellation_cleans_the_observed_machine_and_launches_no_later_proof(self):
        names = [self.WORK, self.ROWS]
        transport = self.transport({}, interrupt="machine-1")
        with self.assertRaises(KeyboardInterrupt):
            fly_gate.run_fly_gate(self.config(*names), [[name] for name in names],
                                  transport=transport, local_execute=None, max_machines=1)
        self.assertEqual(transport.created, ["machine-1"])
        self.assertEqual(transport.cleaned, ["machine-1"])

    def test_cleanup_failure_keeps_a_remote_red_and_blocks_a_green(self):
        green = {"exit_code": 0, "classification": "passed", "incomplete": False, "failures": []}
        for row, expected in ((self.red_row(), 1), (green, 75)):
            with self.subTest(expected=expected), tempfile.TemporaryDirectory() as directory:
                _, output, _ = self.worker(self.WORK, 300, row)
                transport = self.transport({self.WORK: output}, fail_stage="cleanup")
                def offloaded_gate(argv, **kwargs):
                    path = Path(argv[argv.index("--verdict-path") + 1])
                    with mock.patch("agentos.runner.fly_gate.FlyCliTransport", return_value=transport):
                        return subprocess.CompletedProcess(argv, self.gate._run_offloaded_gate(
                            config=self.config(self.WORK), token="", shards=[[self.WORK]], python="unused",
                            verdict_path=path, bounded_release=True))
                with mock.patch.object(self.release.subprocess, "run", side_effect=offloaded_gate):
                    [row] = self.release.fly_proof_checks([self.WORK], [], artifact_root=Path(directory))
                self.assertEqual(row["exit_code"], expected)
                self.assertEqual([item["reason"] for item in row["infrastructure_blockers"]],
                                 ["fly_cleanup_unavailable"])
                self.assertFalse(row["fly_reconciliation_complete"])
                self.assertNotIn("fly_unavailable", row)


class FlyGateUnitModuleStaysHermeticTest(unittest.TestCase):
    def test_registered_module_has_no_forbidden_markers(self):
        from tests.test_test_impact import _scan_forbidden_markers

        source = (ROOT / 'tests/test_fly_gate_unit.py').read_text()
        self.assertEqual(_scan_forbidden_markers('test_fly_gate_unit', source), 0)
        manifest = json.loads(GATE_MANIFEST.read_text())
        self.assertIn('test_fly_gate_unit', {
            module for lane in manifest['canonical_lanes'] for module in lane})


class RootOnlyBytecodeRepairTest(unittest.TestCase):
    """Root-only bytecode left by an ad-hoc root Python breaks contained
    verification for the run user; the gate repairs it before any shard."""

    def test_repairs_only_unreadable_regular_pyc_files_as_root_on_linux(self):
        import stat as _stat
        gate = importlib.util.module_from_spec(importlib.util.spec_from_file_location(
            "test_gate_under_test", Path(__file__).resolve().parents[1] / "tools" / "test_gate.py"))
        gate.__spec__.loader.exec_module(gate)
        with tempfile.TemporaryDirectory() as root:
            library = Path(root) / "python3.14" / "__pycache__"
            library.mkdir(parents=True)
            hidden = library / "linecache.cpython-314.pyc"
            hidden.write_bytes(b"x"); hidden.chmod(0o600)
            public = library / "os.cpython-314.pyc"
            public.write_bytes(b"x"); public.chmod(0o644)
            source = Path(root) / "python3.14" / "linecache.py"
            source.write_text("pass"); source.chmod(0o600)
            link = library / "link.pyc"
            link.symlink_to(hidden)
            self.assertEqual(gate.repair_root_only_bytecode(Path(root), euid=0, platform="linux"),
                             [hidden.as_posix()])
            self.assertEqual(_stat.S_IMODE(hidden.stat().st_mode), 0o644)
            self.assertEqual(_stat.S_IMODE(source.stat().st_mode), 0o600, "sources are not touched")
            hidden.chmod(0o600)
            self.assertEqual(gate.repair_root_only_bytecode(Path(root), euid=1000, platform="linux"), [])
            self.assertEqual(gate.repair_root_only_bytecode(Path(root), euid=0, platform="darwin"), [])
            self.assertEqual(_stat.S_IMODE(hidden.stat().st_mode), 0o600)
