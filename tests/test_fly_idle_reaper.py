"""Hermetic idle-reaper proof: a local process table and a stub Machines API.

The actual idle program runs synchronously in a subprocess. No worker,
database, network, engine, or production state is used.
"""

from contextlib import redirect_stderr
from dataclasses import replace
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from urllib.parse import urlsplit

from agentos.runner import fly_exec
from agentos.runner.fly_exec import FlyExecTransport, FlyMachineSpec
from agentos.runner.host_lease import HostLease
from agentos.runner.remote import RemoteHost


MACHINE_ID = "m1codex2"
DEAD_PID = 2147483647
RUN_ID = "01m86acpdf6cpbn1jfcvf2q0sc"


class StubMachines:
    """Only the lifecycle and idle exec endpoints, with no HTTP listener."""

    def __init__(self, state_root, host):
        self.state_root, self.host = state_root, host
        self.row = {"id": MACHINE_ID, "state": "started"}
        self.calls = []
        self.stop_leases = []
        self.fail_path = None
        self.probe_reply = None

    def http(self, method, url, body, headers, *, timeout=60):
        path = urlsplit(url).path.removeprefix(f"/v1/apps/{self.host.fly.app}")
        self.calls.append((method, path))
        if path == self.fail_path:
            return 400, '{"error":"fixture refusal"}'
        if method == "GET":
            payload = ([self.row] if self.row else []) if path == "/machines" else self.row
        elif path.endswith("/stop"):
            self.stop_leases.append(HostLease.held(self.state_root, self.host.name))
            self.row["state"] = "stopped"
            payload = {}
        elif path.endswith("/exec"):
            command = json.loads(body)["command"]
            assert command[:3] == ["python3", "-c", fly_exec._IDLE_PROGRAM], command
            if self.probe_reply is not None:
                payload = self.probe_reply
            else:
                result = subprocess.run([sys.executable, *command[1:]],
                                        capture_output=True, text=True, timeout=timeout)
                if result.returncode:
                    raise AssertionError(result.stderr)
                observed = json.loads(result.stdout)
                # Disk pressure is unrelated to these fixtures; never housekeep
                # the checkout based on the test host's available disk space.
                observed.update(free=None, total=None)
                payload = {"exit_code": 0, "stdout": json.dumps(observed), "stderr": ""}
        else:
            raise AssertionError((method, path))
        return 200, json.dumps(payload)

    def stops(self):
        return [path for method, path in self.calls if path.endswith("/stop")]


class FlyIdleReaperTest(unittest.TestCase):
    def setUp(self):
        scratch = os.environ.get("AGENTOS_STATE_ROOT")
        if scratch:
            Path(scratch).mkdir(parents=True, exist_ok=True)
        directory = tempfile.TemporaryDirectory(prefix="fly-idle-", dir=scratch)
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.state, self.repo, self.proc = (self.root / name for name in ("core", "repo", "proc"))
        for directory in (self.state, self.repo / ".agentos-remote", self.proc):
            directory.mkdir(parents=True)
        spec = FlyMachineSpec("agentos-exec-codex", MACHINE_ID, "vol_codex2", "lax",
                              "registry.fly.io/codex@sha256:" + "a" * 64, "shared", 2, 4096)
        self.host = RemoteHost("fly-codex-2", "", str(self.repo), ("codex",),
                               kind="fly", os="linux", fly=spec)
        self.api = StubMachines(self.state, self.host)
        self.logs = []
        self.now = 1_800_000_000.0
        self.transport = self.make_transport(log=self.logs.append)
        self.now += fly_exec.IDLE_GRACE_SECONDS + 1
        for name, value in (("PROC_ROOT", str(self.proc)),
                            ("ORACLE_TURN_PREFIX", str(self.root / "no-turns-"))):
            patcher = mock.patch.object(fly_exec, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def make_transport(self, **kwargs):
        return FlyExecTransport(state_root=self.state, token="fixture-token",
                                http=self.api.http, clock=lambda: self.now, **kwargs)

    def run_dir(self, *, enrolled=False, canary=False):
        repo = self.repo.parent / "repositories" / "owner" / "project" if enrolled else self.repo
        state = repo / ".agentos-remote"
        run = state / "canaries" / RUN_ID / "run" if canary else state / "runs" / RUN_ID
        run.mkdir(parents=True, exist_ok=True)
        (run / "launch.json").write_text(json.dumps({"branch": "agentos/" + RUN_ID}))
        return run

    def process(self, run, *, pid=None, module="agentos.runner.remote", launch=None):
        cmdline = self.proc / str(os.getpid() if pid is None else pid) / "cmdline"
        cmdline.parent.mkdir(exist_ok=True)
        args = ["python3", "-I", "-B", "-m", module, "supervise",
                str(run / "launch.json") if launch is None else launch]
        cmdline.write_bytes(b"\0".join(os.fsencode(arg) for arg in args) + b"\0")

    def evaluate(self):
        self.assertFalse(HostLease.held(self.state, self.host.name))
        report = self.transport.stop_idle([self.host])
        self.assertFalse(HostLease.held(self.state, self.host.name))
        return report

    def decision(self, *, action, reason, active=None, uncollected=None, machine_id=MACHINE_ID):
        self.assertEqual(len(self.logs), 1)
        line = self.logs.pop()
        prefix = "fly_exec.stop_idle "
        self.assertTrue(line.startswith(prefix), line)
        payload = json.loads(line[len(prefix):])
        self.assertEqual(payload, {"host": self.host.name, "machine_id": machine_id,
                                  "action": action, "reason": reason,
                                  "active": active, "uncollected": uncollected})
        self.assertEqual(line, prefix + json.dumps(payload, separators=(",", ":")))

    def test_fly_codex_2_live_remote_survives_missing_or_dead_supervisor_pid(self):
        """The idle probe guard missed run 01m86acpdf6cpbn1jfcvf2q0sc on
        fly-codex-2: no host lease, expired activity, no outcome, and a live
        remote launcher whose supervisor.pid was absent or dead.
        """
        run = self.run_dir(enrolled=True)
        self.process(run)
        for supervisor in (None, DEAD_PID):
            with self.subTest(supervisor=supervisor):
                if supervisor is not None:
                    (run / "supervisor.pid").write_text(str(supervisor))
                self.assertEqual(self.evaluate(), [{"host": self.host.name,
                                                   "action": "kept", "reason": "busy"}])
                self.assertEqual(self.api.stops(), [])
                self.assertEqual(self.api.row["state"], "started")
                self.decision(action="kept", reason="probe_busy", active=1, uncollected=0)
        (self.proc / str(os.getpid()) / "cmdline").unlink()
        self.assertEqual(self.evaluate(), [{"host": self.host.name, "machine_id": MACHINE_ID,
                                           "action": "stopped"}])
        self.assertEqual(len(self.api.stops()), 1)
        self.assertEqual(self.api.stop_leases, [True])
        self.decision(action="stopped", reason="idle", active=0, uncollected=0)

    def test_live_process_and_supervisor_are_detected_in_every_scanned_run_root(self):
        for enrolled, canary in ((False, False), (False, True), (True, False), (True, True)):
            run = self.run_dir(enrolled=enrolled, canary=canary)
            for source in ("process", "supervisor", "both"):
                with self.subTest(enrolled=enrolled, canary=canary, source=source):
                    cmdline = self.proc / str(os.getpid()) / "cmdline"
                    if source == "supervisor":
                        cmdline.unlink()
                    else:
                        self.process(run)
                    if source != "process":
                        (run / "supervisor.pid").write_text(str(os.getpid()))
                    self.assertEqual(self.evaluate()[0]["reason"], "busy")
                    self.decision(action="kept", reason="probe_busy", active=1, uncollected=0)
            (run / "outcome").write_text('{"status":"cancelled"}')
        self.assertEqual(self.api.stops(), [])

    def test_live_pid_without_launch_file_keeps_the_machine(self):
        run = self.run_dir()
        (run / "launch.json").unlink()
        (run / "supervisor.pid").write_text(str(os.getpid()))
        self.assertEqual(self.evaluate()[0]["reason"], "busy")
        self.assertEqual(self.api.stops(), [])
        self.decision(action="kept", reason="probe_busy", active=1, uncollected=0)

    def test_dead_or_unrelated_processes_do_not_keep_a_machine(self):
        run = self.run_dir()
        for kwargs in ({"pid": DEAD_PID}, {"module": "other.module"},
                       {"module": "agentos.runner.remote.extra"},
                       {"launch": str(run / "launch.json") + ".other"},
                       {"launch": str(run.parent / "other" / "launch.json")}):
            with self.subTest(kwargs=kwargs):
                self.api.row["state"] = "started"
                self.process(run, **kwargs)
                self.assertEqual(self.evaluate()[0]["action"], "stopped")
                self.decision(action="stopped", reason="idle", active=0, uncollected=0)

    def test_succeeded_candidate_keeps_machine_until_collected(self):
        run = self.run_dir(enrolled=True)
        (run / "outcome").write_text('{"status":"succeeded"}')
        self.process(run)  # A lingering launcher with an outcome is no longer active.
        self.assertEqual(self.evaluate()[0]["reason"], "busy")
        self.assertEqual(self.api.stops(), [])
        self.decision(action="kept", reason="probe_busy", active=0, uncollected=1)
        marker = run.parent.parent / "collected" / hashlib.sha256(("agentos/" + RUN_ID).encode()).hexdigest()
        marker.parent.mkdir()
        marker.touch()
        self.assertEqual(self.evaluate()[0]["action"], "stopped")
        self.decision(action="stopped", reason="idle", active=0, uncollected=0)

    def test_recent_activity_logs_without_probing(self):
        self.transport._activity[self.host.name] = self.now
        self.assertEqual(self.evaluate(), [{"host": self.host.name, "action": "kept",
                                           "reason": "recent_activity"}])
        self.assertFalse(any(path.endswith("/exec") for _, path in self.api.calls))
        self.decision(action="kept", reason="recent_activity")

    def test_held_lease_logs_without_probing(self):
        lease = HostLease(self.state, self.host.name)
        self.assertTrue(lease.acquire(0))
        self.addCleanup(lease.release)
        self.assertEqual(self.transport.stop_idle([self.host]),
                         [{"host": self.host.name, "action": "kept", "reason": "busy"}])
        self.assertFalse(any(path.endswith("/exec") for _, path in self.api.calls))
        self.assertEqual(self.api.stops(), [])
        self.decision(action="kept", reason="lease_held")

    def test_api_errors_log_once_and_release_the_lease(self):
        for endpoint, counts in (("", (None, None)), ("/exec", (None, None)), ("/stop", (0, 0))):
            with self.subTest(endpoint=endpoint):
                self.api.fail_path = "/machines/" + MACHINE_ID + endpoint
                self.assertEqual(self.evaluate(), [{"host": self.host.name, "action": "error",
                                                   "reason": "fly_exec.api_failed"}])
                self.decision(action="error", reason="fly_exec.api_failed",
                              active=counts[0], uncollected=counts[1])

    def test_unobservable_probe_logs_and_keeps_machine(self):
        for reply in ({"exit_code": 1, "stdout": "", "stderr": "probe failed"},
                      {"exit_code": 0, "stdout": "null", "stderr": ""}):
            with self.subTest(reply=reply):
                self.api.probe_reply = reply
                self.assertEqual(self.evaluate()[0]["reason"], "unobservable")
                self.decision(action="kept", reason="unobservable")
        self.assertEqual(self.api.stops(), [])

    def test_absent_and_not_started_hosts_log_without_changing_reports(self):
        self.api.row["state"] = "stopped"
        self.assertEqual(self.evaluate(), [])
        self.decision(action="kept", reason="not_started")
        self.host = replace(self.host, fly=replace(self.host.fly, machine=""))
        self.api.row = None
        self.assertEqual(self.evaluate(), [])
        self.decision(action="absent", reason="machine_absent", machine_id=None)

    def test_default_logger_emits_one_flushed_stderr_line_per_fly_host(self):
        transport = self.make_transport()
        stderr = mock.Mock(wraps=io.StringIO())
        ssh = replace(self.host, name="ssh-host", kind="ssh", fly=None)
        with redirect_stderr(stderr):
            report = transport.stop_idle([self.host, ssh])
        self.assertEqual(report[0]["reason"], "recent_activity")
        stderr.flush.assert_called_once_with()
        self.logs.extend(stderr.getvalue().splitlines())
        self.decision(action="kept", reason="recent_activity")


if __name__ == "__main__":
    unittest.main()
