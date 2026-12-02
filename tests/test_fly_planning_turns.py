"""Durable Fly planning turns, with files and an in-process fake worker."""

from contextlib import contextmanager
import base64
import copy
import hashlib
import io
import json
from pathlib import Path
import shutil
import tarfile
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from agentos.oracle.remote_turn import worker_turn
from agentos.runner import fly_exec
from agentos.runner.fly_exec import FlyExecTransport, FlyPlanningTurns
from agentos.runner.host_lease import HostLease
from agentos.runner.remote import RemoteError, RemoteHost


class FakeFly:
    """Exercise the actual worker fences and digest-checked return transfer."""

    _pull = FlyExecTransport._pull
    _refused = staticmethod(FlyExecTransport._refused)

    def __init__(self, root):
        self.root = root
        self.machine = "machine-123"
        self.calls = []
        self.launches = 0
        self.providers = 0
        self.elapsed = 0.0
        self.limit = None
        self.uncertain = False
        self.before_launch = None
        self.corrupt = False
        self.denied = False

    def _monotonic(self):
        return self.elapsed

    def _sleep(self, seconds):
        self.elapsed += seconds

    @contextmanager
    def deadline(self, host, seconds):
        previous = self.limit
        self.limit = self.elapsed + seconds
        try:
            yield
        finally:
            self.limit = previous

    def remaining(self, maximum=60):
        return min(maximum, self.limit - self.elapsed)

    def planning_host_lease(self, host):
        return HostLease(self.root, host.name, monotonic=self._monotonic, sleep=self._sleep)

    def placement_guard(self, host, **options):
        self.calls.append(("guard", options))
        if self.denied:
            raise self._refused("fly_exec.disabled", host)

    def ensure_started(self, host, **options):
        self.calls.append(("start", options))
        return self.machine

    def _started_machine(self, host):
        self.calls.append(("observe", host.name))
        return self.machine

    def push_bytes(self, host, machine, data, *, path, timeout):
        self.calls.append(("push", machine, timeout))
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)

    def provider(self, root, seconds):
        self.providers += 1
        self.provider_root = Path(root)
        self.request = json.loads((self.provider_root / "request.json").read_text())
        self.snapshot = (self.provider_root / "snapshot.tar.gz").read_bytes()
        self.seconds = seconds

    def finish(self, stdout="complete plan\n", stderr="", status=None):
        self.provider_root.joinpath("stdout").write_text(stdout)
        self.provider_root.joinpath("stderr").write_text(stderr)
        self.provider_root.joinpath("status.json").write_text(json.dumps(
            {"exit_code": 0} if status is None else status))

    def _checked(self, host, machine, command, *, stdin=None, timeout=30, **options):
        self.calls.append(("exec", machine, timeout))
        program, args = command[2], command[3:]
        output = ""
        if program == fly_exec._PLANNING_LAUNCH:
            self.launches += 1
            if self.before_launch:
                self.before_launch()
            with mock.patch.object(fly_exec, "_planning_start_waiter", side_effect=self.provider):
                fly_exec._launch_planning_turn(args[0], json.loads(stdin))
            if self.uncertain:
                raise self._refused("fly_exec.exec_timeout", host)
        elif program == fly_exec._PLANNING_POLL:
            output = json.dumps(fly_exec._poll_planning_turn(args[0], json.loads(stdin), args[1]))
        elif program == fly_exec._READ_PROGRAM:
            with Path(args[0]).open("rb") as stream:
                stream.seek(int(args[1]))
                data = stream.read(int(args[2]))
            output = base64.b64encode(b"altered" if self.corrupt else data).decode()
        elif program == fly_exec._FINISH_PROGRAM:
            shutil.rmtree(args[0])
        else:
            Path(args[0]).touch()
        return {"exit_code": 0, "stdout": output, "stderr": ""}

    _exec = _checked


class FlyPlanningTurnsTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.records = self.root / "records"
        self.fly = FakeFly(self.root)
        self.host = RemoteHost(name="fly-codex", destination="codex-app",
                               repository_path=str(self.root / "repository"), engines=("codex",),
                               kind="fly", os="linux", fly=SimpleNamespace(app="codex-app"))
        self.request = {"engine": "codex", "argv": ["codex", "--model", "chosen-model"],
                        "prompt": "Plan this change", "files": {}, "session_key": None}
        archive = io.BytesIO()
        with tarfile.open(fileobj=archive, mode="w:gz") as stream:
            data = b"answer = 42\n"
            info = tarfile.TarInfo("source.py")
            info.size = len(data)
            stream.addfile(info, io.BytesIO(data))
        self.snapshot = archive.getvalue()
        self.turns = FlyPlanningTurns(self.fly, self.records)

    def launch(self, **options):
        return self.turns.launch(self.host, "planning-1", self.request, self.snapshot, **options)

    def fresh(self):
        return FlyPlanningTurns(self.fly, self.records)

    def test_matching_engine_snapshot_and_complete_terminal_result(self):
        launched = self.launch(timeout_seconds=321)
        self.assertEqual(self.fly.providers, 1)
        self.assertEqual(Path(self.fly.request["argv"][0]).name, "codex")
        self.assertEqual(self.fly.request["argv"][1:], self.request["argv"][1:])
        self.assertEqual(self.fly.request["engine"], self.request["engine"])
        self.assertEqual(self.fly.snapshot, self.snapshot)
        self.assertEqual(self.fly.seconds, 321)
        self.assertEqual(launched["binding"]["snapshot_sha256"], hashlib.sha256(self.snapshot).hexdigest())
        self.assertEqual(launched["binding"]["machine"], self.fly.machine)
        self.assertIn(("start", {"create": False, "repository_required": False}), self.fly.calls)
        self.assertIsNone(self.turns.collect(self.host, "planning-1"))
        output = "完整 plan\n" * 400000
        def contained_provider(request, *, repository, runtime, on_output, session_root):
            self.assertEqual(request["engine"], "codex")
            self.assertEqual(Path(request["argv"][0]).name, request["engine"])
            self.assertEqual((repository / "source.py").read_text(), "answer = 42\n")
            on_output("partial plan")
            return output, 0, "diagnostic\n"
        with mock.patch("agentos.runner.linux_sandbox.run_oracle_readonly", side_effect=contained_provider) as run, \
                mock.patch("signal.signal"):
            worker_turn(self.fly.provider_root)
        self.assertEqual(run.call_count, 1)
        result = self.fresh().collect(self.host, "planning-1")
        self.assertEqual(result["binding"], launched["binding"])
        self.assertEqual(result["stdout"], output)
        self.assertEqual(result["stderr"], "diagnostic\n")
        self.assertEqual(result["outcome"], {"status": "succeeded", "exit_code": 0})
        self.assertTrue(self.fly.provider_root.joinpath("collected").exists())

    def test_fresh_transport_collects_without_launching_and_repeated_collection_is_cached(self):
        launched = self.launch()
        self.assertEqual(self.fresh().launch(self.host, "planning-1", self.request, self.snapshot), launched)
        replacement = FakeFly(self.root)
        replacement.provider_root = self.fly.provider_root
        replacement.finish()
        restarted = FlyPlanningTurns(replacement, self.records)
        observed = restarted.poll(self.host, "planning-1")
        result = observed["result"]
        self.assertEqual(observed["phase"], "collected")
        replacement.calls.clear()
        self.assertEqual(restarted.collect(self.host, "planning-1"), result)
        self.assertEqual(replacement.calls, [])
        self.assertEqual((self.fly.providers, replacement.providers), (1, 0))
        self.assertEqual((self.fly.launches, replacement.launches), (1, 0))

    def test_reservation_precedes_detached_launch_and_uncertain_response_is_adopted(self):
        def inspect_reservation():
            saved = json.loads(next(self.records.glob("*.json")).read_text())
            self.assertEqual(saved["phase"], "launch_unknown")
            self.assertEqual(saved["binding"]["engine"], "codex")
            self.assertEqual(saved["binding"]["snapshot_sha256"], hashlib.sha256(self.snapshot).hexdigest())
        self.fly.before_launch = inspect_reservation
        self.fly.uncertain = True
        with self.assertRaises(RemoteError):
            self.launch()
        self.assertEqual(self.fresh().launch(self.host, "planning-1", self.request, self.snapshot)["phase"],
                         "launch_unknown")
        self.assertIsNone(self.fresh().collect(self.host, "planning-1"))
        self.fly.finish()
        self.assertEqual(self.fresh().collect(self.host, "planning-1")["outcome"]["status"], "succeeded")
        self.assertEqual((self.fly.launches, self.fly.providers), (1, 1))

    def test_uncertain_response_before_provider_never_relaunches(self):
        with mock.patch.object(self.fly, "_checked", side_effect=RemoteError(
                self.fly._refused("fly_exec.exec_timeout", self.host).failure)):
            with self.assertRaises(RemoteError):
                self.launch()
        self.assertEqual(self.launch()["phase"], "launch_unknown")
        with self.assertRaises(FileNotFoundError):
            self.fresh().collect(self.host, "planning-1")
        self.assertEqual(self.fly.providers, 0)

    def test_conflicting_request_snapshot_engine_host_and_timeout_are_refused(self):
        self.launch()
        changes = ({"prompt": "different"}, {"argv": ["codex", "--other"]},
                   {"files": {"input.txt": "eA=="}}, {"session_key": "different"}, {"engine": "claude"})
        for change in changes:
            with self.subTest(change=change), self.assertRaises(RemoteError):
                self.fresh().launch(self.host, "planning-1", {**self.request, **change}, self.snapshot)
        with self.assertRaises(RemoteError):
            self.fresh().launch(self.host, "planning-1", self.request, self.snapshot + b"changed")
        with self.assertRaises(RemoteError):
            self.launch(timeout_seconds=123)
        with self.assertRaises(ValueError):
            self.fresh().launch(self.host, "planning-1", {**self.request, "argv": ["claude"]}, self.snapshot)
        host = copy.copy(self.host)
        object.__setattr__(host, "name", "other-host")
        with self.assertRaises(RemoteError):
            self.fresh().poll(host, "planning-1")
        self.assertEqual((self.fly.providers, self.fly.launches), (1, 1))

    def test_replaced_machine_and_missing_output_cannot_succeed(self):
        self.launch()
        self.fly.machine = "replacement-456"
        with self.assertRaises(RemoteError):
            self.fresh().collect(self.host, "planning-1")
        self.fly.machine = "machine-123"
        self.fly.finish()
        self.fly.provider_root.joinpath("stderr").unlink()
        with self.assertRaises(FileNotFoundError):
            self.fresh().collect(self.host, "planning-1")
        self.assertEqual(self.launch()["phase"], "launched")
        self.assertEqual(self.fly.providers, 1)

    def test_incomplete_outcomes_are_never_success(self):
        self.launch()
        for status in ({}, {"exit_code": None}, {"exit_code": True}, {"exit_code": "0"},
                       {"exit_code": 256}, {"error": ""}, []):
            with self.subTest(status=status):
                self.fly.finish(status=status)
                with self.assertRaises(ValueError):
                    self.fresh().collect(self.host, "planning-1")
                self.assertFalse(self.fly.provider_root.joinpath("result.json").exists())
        self.assertEqual(self.launch()["phase"], "launched")
        self.assertEqual(self.fly.providers, 1)

    def test_nonzero_exit_and_worker_errors_are_terminal_failures(self):
        self.launch()
        self.fly.finish("partial", "failure", {"exit_code": 7})
        self.assertEqual(self.fresh().collect(self.host, "planning-1")["outcome"],
                         {"status": "failed", "exit_code": 7})
        self.turns.launch(self.host, "planning-2", self.request, self.snapshot)
        self.fly.provider_root.joinpath("status.json").write_text(json.dumps({"error": "timeout"}))
        failed = self.fresh().collect(self.host, "planning-2")
        self.assertEqual(failed["outcome"], {"status": "failed", "error": "timeout"})
        self.assertEqual((failed["stdout"], failed["stderr"]), ("", ""))

    def test_worker_fence_and_remote_bindings_fail_closed(self):
        record = self.launch()
        binding = record["binding"]
        root = binding["root"]
        with mock.patch.object(fly_exec, "_planning_start_waiter", side_effect=self.fly.provider):
            fly_exec._launch_planning_turn(root, binding)
        self.assertEqual(self.fly.providers, 1)
        changed = {**binding, "request_id": "other"}
        with self.assertRaises(ValueError):
            fly_exec._launch_planning_turn(root, changed)
        self.fly.finish()
        self.fly.provider_root.joinpath("binding.json").write_text(json.dumps(changed))
        with self.assertRaises(ValueError):
            self.fresh().collect(self.host, "planning-1")
        self.assertEqual(self.fly.providers, 1)

    def test_remote_digest_and_local_collection_are_atomic(self):
        self.launch()
        self.fly.finish("all output")
        self.fly.corrupt = True
        with self.assertRaises(RemoteError):
            self.fresh().collect(self.host, "planning-1")
        self.assertNotEqual(self.launch()["phase"], "collected")
        self.fly.corrupt = False
        original = fly_exec._atomic_turn_json
        def fail_local(path, value):
            if path.parent == self.records:
                raise OSError("interrupted local collection")
            return original(path, value)
        with mock.patch.object(fly_exec, "_atomic_turn_json", side_effect=fail_local):
            with self.assertRaises(OSError):
                self.fresh().collect(self.host, "planning-1")
        self.assertNotEqual(self.launch()["phase"], "collected")
        self.assertFalse(self.fly.provider_root.joinpath("collected").exists())
        self.assertEqual(self.fresh().collect(self.host, "planning-1")["stdout"], "all output")
        self.assertEqual(self.fly.providers, 1)

    def test_poll_is_bounded_and_never_starts_a_machine(self):
        self.launch()
        self.fly.calls.clear()
        observed = self.fresh().poll(self.host, "planning-1", timeout_seconds=2)
        self.assertEqual(observed["phase"], "launched")
        self.assertEqual(self.fly.elapsed, 0)
        self.assertFalse(any(call[0] == "start" for call in self.fly.calls))
        self.assertTrue(all(call[2] <= 2 for call in self.fly.calls if call[0] == "exec"))
        for seconds in (0, -1, 61, float("inf")):
            with self.assertRaises(ValueError):
                self.fresh().poll(self.host, "planning-1", timeout_seconds=seconds)

    def test_placement_and_held_host_lease_are_respected(self):
        self.fly.denied = True
        with self.assertRaises(RemoteError):
            self.launch()
        self.fly.denied = False
        lease = self.fly.planning_host_lease(self.host)
        self.assertTrue(lease.acquire(0))
        try:
            with self.assertRaises(RemoteError):
                self.launch()
        finally:
            lease.release()
        self.assertEqual(self.fly.providers, 0)
        self.assertEqual(list(self.records.glob("*.json")), [])


if __name__ == "__main__":
    unittest.main()
