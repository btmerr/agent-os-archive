"""Hermetic proof of the Fly execution transport against a stub Machines API.

The stub keeps Machine lifecycle in memory and answers the exec endpoint by
running the requested command in a disposable directory, so the remote-side
programs (launch, poll, cancel, bundle, tar, chunked reads) execute for real.
A ``python3`` shim on the stub Machine's PATH replaces only the remote
launcher (``-m agentos.runner.remote launch``) with a small fake supervisor.
No Fly API, network, credential or engine is touched.
"""

from __future__ import annotations

import base64
import glob
import hashlib
import io
from contextlib import redirect_stdout, redirect_stderr
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import time

from tests.support import wait_until
from types import MappingProxyType, SimpleNamespace
import unittest
from unittest import mock

from agentos import admission as admission_mod
from agentos.runner import fly_exec
from agentos.runner.fly_exec import (
    FlyExecTransport, HostRoutingTransport, MachineMinutesLedger, stop_idle_hosts,
)
from agentos.runner.adapter import PreparedRun
from agentos.runner.remote import (
    HostConfigError, RemoteError, RemoteHost, diagnose_hosts, fetch_candidate,
    hosts_registry_identity, load_hosts, TransportFailure,
    SNAPSHOT_MISSING, SNAPSHOT_MIXED, SNAPSHOT_UNVERIFIABLE, ConfigurationSnapshotError,
    bind_configuration_snapshot, capture_configuration_snapshot, checked_configuration_binding,
    prepared_configuration_snapshot, prepared_tool_descriptions, skill_snapshot,
    tool_description_snapshot, verify_configuration_snapshot, worktree_skill_files,
)
from agentos.runner.worktrees import WorktreeError, WorktreeManager
from tests.factories import NativeGraphCase
from tests.native_case import refuse_sqlite_graph
from tests.test_remote_runner import (
    OVERSIZED_CAP, OVERSIZED_DETAIL, OVERSIZED_EVIDENCE, RUN_EVIDENCE, RUN_SCRATCH,
    SCRATCH_EXCEEDED_CAP, tree_files, write_run_tree,
)


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


TOKEN = "fly-test-token-5f3c9a1e77d24b0b"
APP = "agentos-exec-claude"
DIGEST = "sha256:" + "a" * 64
IMAGE = f"registry.fly.io/{APP}@{DIGEST}"
VOLUME = "vol_claudelogin01"
NOW = 1_800_000_000.0
LINUX = {"os": "linux", "architecture": "x86_64", "minimum_version": None, "capabilities": []}

SUPERVISOR = '''
import json, os, sys, time
args = sys.argv[1:]
request = args[args.index("launch") + 1]
run_dir = os.path.dirname(request)
req = json.load(open(request))
with open(os.path.join(run_dir, ".argv.tmp"), "w") as stream:
    json.dump({"argv": args}, stream)
os.replace(os.path.join(run_dir, ".argv.tmp"), os.path.join(run_dir, "argv.json"))
def settle(outcome):
    tmp = os.path.join(run_dir, ".outcome.tmp")
    with open(tmp, "w") as stream:
        json.dump(outcome, stream)
    os.replace(tmp, os.path.join(run_dir, "outcome"))
deadline = time.time() + 20
while time.time() < deadline:
    if os.path.exists(os.path.join(run_dir, "control")):
        settle({"status": "cancelled", "run_id": req["run_id"]}); sys.exit(0)
    if os.path.exists(os.path.join(run_dir, "finish")):
        settle({"status": "succeeded", "run_id": req["run_id"]}); sys.exit(0)
    time.sleep(0.02)
settle({"status": "lost", "run_id": req["run_id"]})
'''

PYTHON_SHIM = '''#!/bin/sh
if [ "$1" = "-I" ] && [ "$2" = "-B" ] && [ "$3" = "-m" ] && [ "$4" = "agentos.runner.remote" ]; then
  exec "$FAKE_PYTHON" "$FAKE_SUPERVISOR" "$@"
fi
exec "$FAKE_PYTHON" "$@"
'''


def fly_entry(repository_path, *, machine="auto", **overrides):
    entry = {
        "name": "fly-claude", "kind": "fly", "repository_path": str(repository_path),
        "engines": ["claude"], "engine_slots": {"claude": 1},
        "os": "linux", "architecture": "x86_64", "version": "6.1", "capabilities": [],
        "fly": {"app": APP, "machine": machine, "volume": VOLUME, "region": "lax",
                "image": IMAGE, "size": {"cpu_kind": "shared", "cpus": 2, "memory_mb": 4096}},
    }
    entry.update(overrides)
    return entry


#: What the real exec endpoint answers for a body over its limit.
PAYLOAD_TOO_LARGE = json.dumps({"exit_code": 0, "exit_signal": 0, "stdout": "",
                                "stderr": "Unhandled rejection: Rejection([PayloadTooLarge])"})


def fly_refusal(payload):
    """The real exec endpoint ignores stdin and refuses a body over ~16 KiB."""
    assert "stdin" not in payload, "exec stdin is never delivered"
    return len(json.dumps(payload).encode()) > 16 * 1024


def carried(command, take=None):
    """The inner command and its input, unwrapped from the argv carrier."""
    command = list(command)
    if len(command) < 3 or command[2] != fly_exec._STDIN_PROGRAM:
        return command, b""
    staged, pad = command[3], command[4]
    data = base64.b64decode(command[5])
    if staged:
        if take is None:
            data = Path(staged).read_bytes(); os.unlink(staged)
        else:
            data = take(staged)
    if pad:
        key = Path(pad).read_bytes(); os.unlink(pad)
        data = bytes(a ^ b for a, b in zip(data, key))
    return command[6:], data


def git(cwd, *args):
    env = {"PATH": "/usr/bin:/bin", "HOME": str(cwd), "GIT_CONFIG_NOSYSTEM": "1", "LC_ALL": "C"}
    if os.environ.get("DEVELOPER_DIR"):
        env["DEVELOPER_DIR"] = os.environ["DEVELOPER_DIR"]
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                           "-c", "commit.gpgsign=false", *args], cwd=cwd, env=env,
                          check=True, capture_output=True, text=True).stdout.strip()


class StubMachines:
    """In-memory Machines API for one app; exec runs in a disposable root."""

    def __init__(self, root: Path, machines=()):
        self.root = root
        self.machines = {row["id"]: dict(row) for row in machines}
        self.calls: list[dict] = []
        self.serial = 0
        self.fail_next: tuple[int, str] | None = None
        self.mutate = None
        shims = root / "shims"
        shims.mkdir(parents=True, exist_ok=True)
        (shims / "python3").write_text(PYTHON_SHIM)
        (shims / "claude").write_text("#!/bin/sh\necho 'claude 9.9.9 (stub)'\n")
        for shim in shims.iterdir():
            shim.chmod(0o755)
        (root / "supervisor.py").write_text(SUPERVISOR)
        self.env = {"PATH": f"{shims}:/usr/bin:/bin", "HOME": str(root), "LC_ALL": "C",
                    "FAKE_PYTHON": sys.executable, "FAKE_SUPERVISOR": str(root / "supervisor.py")}
        if os.environ.get("DEVELOPER_DIR"):
            self.env["DEVELOPER_DIR"] = os.environ["DEVELOPER_DIR"]

    def http(self, method, url, body, headers, *, timeout=60):
        if hasattr(self, "advance"):
            self.advance(min(0.01, timeout))
        prefix = f"https://api.machines.dev/v1/apps/{APP}"
        assert url.startswith(prefix), url
        path = url[len(prefix):]
        payload = json.loads(body) if body else None
        self.calls.append({"method": method, "path": path, "body": payload,
                           "authorization": headers.get("Authorization")})
        if headers.get("Authorization") != f"Bearer {TOKEN}":
            return 401, '{"error":"unauthorized"}'
        if self.fail_next is not None:
            status, text = self.fail_next
            self.fail_next = None
            return status, text
        if path == "/machines":
            if method == "GET":
                return 200, json.dumps(list(self.machines.values()))
            self.serial += 1
            row = {"id": f"created{self.serial:04d}", "name": payload["name"], "state": "started",
                   "region": payload["region"], "config": payload["config"],
                   "image_ref": {"digest": payload["config"]["image"].rsplit("@", 1)[1]}}
            self.machines[row["id"]] = row
            return 200, json.dumps(row)
        parts = path.split("/")
        row = self.machines.get(parts[2])
        if row is None:
            return 404, '{"error":"not found"}'
        action = parts[3] if len(parts) > 3 else None
        if action is None:
            return 200, json.dumps(row)
        if action == "start":
            row["state"] = "started"
            return 200, "{}"
        if action == "stop":
            row["state"] = "stopped"
            return 200, "{}"
        if action == "exec":
            if row["state"] != "started":
                return 412, '{"error":"machine not started"}'
            if fly_refusal(payload):
                return 200, PAYLOAD_TOO_LARGE
            command, stdin = carried(payload["command"])
            if len(command) > 2 and command[2] == fly_exec._HOUSEKEEPING_START_PROGRAM:
                # The detached housekeeping body runs inline, like the fetch.
                command = ["python3", "-c", fly_exec._HOUSEKEEPING_PROGRAM, *command[3:]]
            if len(command) > 2 and command[2] == fly_exec._FETCH_START_PROGRAM:
                repo, bundle, fetch_dir = command[3:6]
                directory = Path(fetch_dir); directory.mkdir(parents=True, exist_ok=True)
                fetched = subprocess.run(["git", "-C", repo, "fetch", "--no-tags", "-q", bundle,
                                          "+refs/*:refs/agentos/core/*"],
                    capture_output=True, text=True, env=self.env, timeout=timeout)
                os.unlink(bundle)
                (directory / "status.json").write_text(json.dumps({
                    "exit_code": fetched.returncode, "stderr_tail": fetched.stderr[-400:]}))
                completed = subprocess.CompletedProcess(command, 0, b"", b"")
            elif len(command) > 2 and command[2] == fly_exec._FETCH_WAIT_PROGRAM:
                status = Path(command[3]) / "status.json"
                if status.exists():
                    output = status.read_text()
                else:
                    self.advance(min(float(command[4]), timeout))
                    output = json.dumps({"running": True})
                completed = subprocess.CompletedProcess(command, 0, output.encode(), b"")
            elif command[0] == "python3" and "-c" in command:
                # Interpret the fake worker's data programs in memory. Their
                # bounded git helpers remain real; no provider or API runs.
                position = command.index("-c")
                stdout, stderr = io.StringIO(), io.StringIO()
                cwd, mask = Path.cwd(), os.umask(0o077)
                code = 0
                try:
                    os.chdir(self.root)
                    with mock.patch.dict(os.environ, self.env, clear=True), \
                            mock.patch.object(sys, "argv", ["-c", *command[position + 2:]]), \
                            mock.patch.object(sys, "stdin", io.TextIOWrapper(io.BytesIO(stdin))), \
                            redirect_stdout(stdout), redirect_stderr(stderr):
                        try:
                            exec(compile(command[position + 1], "<fake-worker>", "exec"), {"__name__": "__main__"})
                        except SystemExit as error:
                            code = error.code or 0
                        except Exception as error:
                            code = 1; stderr.write(str(error))
                finally:
                    os.chdir(cwd); os.umask(mask)
                completed = subprocess.CompletedProcess(command, code, stdout.getvalue().encode(), stderr.getvalue().encode())
            else:
                completed = subprocess.run(
                    command, input=stdin,
                    capture_output=True, env=self.env, cwd=self.root,
                    timeout=min(payload["timeout"], timeout))
            stdout = completed.stdout.decode()
            if self.mutate is not None:
                stdout = self.mutate(payload["command"], stdout)
            return 200, json.dumps({"exit_code": completed.returncode, "exit_signal": 0,
                                    "stdout": stdout, "stderr": completed.stderr.decode()})
        return 404, '{"error":"unknown action"}'

    def execs(self):
        return [call["body"]["command"] for call in self.calls if call["path"].endswith("/exec")]


def machine(state="started", *, machine_id="m1machine", image=IMAGE, host="fly-claude"):
    return {"id": machine_id, "name": f"agentos-exec-{host}", "state": state, "region": "lax",
            "config": {"image": image, "metadata": {fly_exec.METADATA_HOST_KEY: host}},
            "image_ref": {"digest": image.rsplit("@", 1)[1]}}


def stub_containment(transport, host, request):
    return {"profile": "linux-profile-v1", "attestation": {"mode": "fly", "host_identity": "stub"},
            "profile_binding": "b" * 64}


class FlyExecCase(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="agentos-fly-exec-")
        self.addCleanup(directory.cleanup)
        self.addCleanup(self._kill_supervisors)
        self.tmp = Path(directory.name).resolve()
        self.state = self.tmp / "state"
        self.state.mkdir()
        self.machine_root = self.tmp / "machine"
        self.repo = self.machine_root / "repo"
        self.repo.mkdir(parents=True)
        self.now = NOW
        self.elapsed = 0.0
        self.policy = {fly_exec.ENABLED_KEY: True, fly_exec.MINUTES_KEY: 120}

    def _kill_supervisors(self):
        for path in glob.glob(str(self.tmp / "machine" / "**" / "supervisor.pid"), recursive=True):
            try:
                os.kill(int(Path(path).read_text().strip()), signal.SIGKILL)
            except (OSError, ValueError):
                pass

    def host(self, **kwargs):
        return RemoteHost.from_dict(fly_entry(self.repo, **kwargs))

    def stub(self, *machines):
        return StubMachines(self.machine_root, machines)

    def advance(self, seconds):
        self.elapsed += seconds

    def transport(self, app, **kwargs):
        app.advance = self.advance
        options = dict(state_root=self.state, token=TOKEN, http=app.http,
                       policy=lambda key: self.policy[key], containment=stub_containment,
                       repository_access=lambda: None,
                       clock=lambda: self.now, monotonic=lambda: self.elapsed,
                       sleep=self.advance, poll_seconds=0.1,
                       state_polls=3, private_address="")
        options.update(kwargs)
        return FlyExecTransport(**options)

    def request(self, run_id="run-0001"):
        remote = f"{self.repo}/.agentos-remote"
        return {"run_id": run_id, "run_dir": f"{remote}/runs/{run_id}",
                "repository_path": str(self.repo), "worktree_path": f"{remote}/worktrees/{run_id}",
                "branch": f"agentos/{run_id}", "base_branch": "main", "base_commit": "c" * 40,
                "origin": "https://example.invalid/repo.git", "engine": "claude", "model": None,
                "network": False, "prompt": "Change one line.", "writable_paths": ["docs/"],
                "limits": {}, "timeout_seconds": 60.0}

    def worker_image(self, engine="claude", version="claude 9.9.9 (stub)"):
        """Point the engine canary at the stub Machine's pinned CLI and record."""
        from agentos.runner import adapter, linux_sandbox
        record = self.machine_root / "agentos-engine-versions.txt"
        record.write_text(f"engine-version {engine}: {version}\n")
        stack = [mock.patch.object(adapter, "WORKER_BIN", self.machine_root / "shims"),
                 mock.patch.object(adapter, "WORKER_PIN_RECORD", record),
                 mock.patch.object(linux_sandbox, "WORKER_HOME", str(self.machine_root / "home"))]
        for patch in stack:
            patch.start()
            self.addCleanup(patch.stop)

    def wait_status(self, transport, host, location, wanted):
        def reached():
            outcome = transport.poll(host, location)
            return outcome if outcome.get("status") == wanted else None
        return wait_until(reached, describe=f"run reached {wanted}",
                          evidence=lambda: transport.poll(host, location))

    def assertRefused(self, code, call, *args, **kwargs):
        with self.assertRaises(RemoteError) as caught:
            call(*args, **kwargs)
        self.assertEqual(caught.exception.code, code, str(caught.exception))
        return caught.exception


class NativeFlyExecCase(FlyExecCase, NativeGraphCase):
    """FlyExecCase with a PostgreSQL ProjectGraph for code that records to the graph.

    The service state root is the Fly fixture's ``self.state``.
    """

    def setUp(self):
        NativeGraphCase.setUp(self)
        FlyExecCase.setUp(self)
        self.root = self.tmp


class HostRegistryTest(FlyExecCase):
    def test_fly_entry_round_trips_and_ssh_shape_is_unchanged(self):
        host = self.host()
        self.assertEqual((host.kind, host.destination, host.fly.app, host.fly.machine),
                         ("fly", APP, APP, ""))
        self.assertEqual(RemoteHost.from_dict(host.to_dict()), host)
        self.assertEqual(host.to_dict()["fly"]["machine"], "auto")
        ssh = RemoteHost.from_dict({
            "name": "jamburgr", "destination": "brian@jamburgr", "repository_path": "/srv/a",
            "engines": ["codex"], "os": "darwin", "architecture": "arm64", "version": "15",
            "capabilities": ["macos"]})
        self.assertEqual(ssh.kind, "ssh")
        self.assertNotIn("kind", ssh.to_dict())
        self.assertEqual(hosts_registry_identity([ssh]), hosts_registry_identity(
            [RemoteHost.from_dict(ssh.to_dict())]))

    def test_darwin_and_undeclared_platform_missions_are_refused(self):
        host = self.host()
        self.assertTrue(host.supports(LINUX))
        self.assertFalse(host.supports({**LINUX, "os": "darwin"}))
        self.assertFalse(host.supports({**LINUX, "capabilities": ["xcode"]}))
        self.assertFalse(host.supports({**LINUX, "capabilities": ["ios-simulator"]}))
        self.assertFalse(host.supports(None))

    def test_invalid_fly_entries_are_refused(self):
        cases = {
            "hosts.fly_os_invalid": {"os": "darwin"},
            "hosts.fly_capability_invalid": {"capabilities": ["xcode"]},
            "hosts.fly_engines_invalid": {"engines": ["claude", "codex"]},
            "hosts.fly_destination_invalid": {"destination": "brian@jamburgr"},
            "hosts.kind_invalid": {"kind": "ssh"},
        }
        for code, override in cases.items():
            with self.subTest(code=code), self.assertRaises(HostConfigError) as caught:
                RemoteHost.from_dict(fly_entry(self.repo, **override))
            self.assertEqual(caught.exception.code, code)
        unpinned = fly_entry(self.repo)
        unpinned["fly"] = {**unpinned["fly"], "image": f"registry.fly.io/{APP}:latest"}
        with self.assertRaises(HostConfigError) as caught:
            RemoteHost.from_dict(unpinned)
        self.assertEqual(caught.exception.code, "hosts.fly_image_unpinned")

    def test_several_machines_may_share_one_app(self):
        # Owner ruling 2026-10-27: more claude and codex capacity. Each host
        # is its own Machine and volume in the app; the app's one engine and
        # credential are shared, so the engine must agree.
        first = fly_entry(self.repo, machine="00000000000005")
        second = fly_entry(self.repo, name="fly-claude-2", machine="00000000000006")
        second["fly"] = {**second["fly"], "volume": "vol_PLACEHOLDER0001"}
        path = self.state / "hosts.json"
        path.write_text(json.dumps({"hosts": [first, second]}))
        self.assertEqual([host.name for host in load_hosts(self.state)], ["fly-claude", "fly-claude-2"])
        refusals = {
            "hosts.fly_app_engine_mismatch": {**second, "engines": ["codex"], "engine_slots": {"codex": 1}},
            "hosts.fly_app_machine_duplicate": {**second, "fly": {**second["fly"], "machine": "00000000000005"}},
            "hosts.fly_app_volume_duplicate": {**second, "fly": {**second["fly"], "volume": first["fly"]["volume"]}},
        }
        for code, entry in refusals.items():
            with self.subTest(code=code):
                path.write_text(json.dumps({"hosts": [first, entry]}))
                with self.assertRaises(HostConfigError) as caught:
                    load_hosts(self.state)
                self.assertEqual(caught.exception.code, code)
        # Two hosts that would both create a Machine on first use would race.
        path.write_text(json.dumps({"hosts": [fly_entry(self.repo), {**second, "fly": {**second["fly"], "machine": "auto"}}]}))
        with self.assertRaises(HostConfigError) as caught:
            load_hosts(self.state)
        self.assertEqual(caught.exception.code, "hosts.fly_app_machine_duplicate")


class LifecycleTest(FlyExecCase):
    def test_start_from_stopped_then_exec(self):
        app = self.stub(machine("stopped"))
        transport = self.transport(app)
        result = transport.run(self.host(machine="m1machine"), ["/bin/sh", "-c", "printf hello"])
        self.assertEqual(result["stdout"], "hello")
        self.assertEqual(app.machines["m1machine"]["state"], "started")
        self.assertIn(("POST", "/machines/m1machine/start"),
                      [(call["method"], call["path"]) for call in app.calls])
        ledger = json.loads((self.state / fly_exec.USAGE_FILENAME).read_text())
        self.assertEqual(ledger["intervals"], [
            {"app": APP, "machine": "m1machine", "start": NOW, "end": None}])

    def test_create_on_first_use_mounts_the_login_volume(self):
        app = self.stub()
        transport = self.transport(app)
        transport.run(self.host(), ["/bin/sh", "-c", "true"])
        created = [call for call in app.calls if (call["method"], call["path"]) == ("POST", "/machines")]
        self.assertEqual(len(created), 1)
        config = created[0]["body"]["config"]
        self.assertEqual(config["mounts"], [{"volume": VOLUME, "path": "/data"}])
        self.assertEqual(config["image"], IMAGE)
        self.assertEqual(config["guest"], {"cpu_kind": "shared", "cpus": 2, "memory_mb": 4096})
        self.assertEqual(config["metadata"][fly_exec.METADATA_HOST_KEY], "fly-claude")
        self.assertEqual(config["env"], {"AGENTOS_EXEC_ENGINE": "claude"})
        transport.run(self.host(), ["/bin/sh", "-c", "true"])
        self.assertEqual(len([c for c in app.calls if (c["method"], c["path"]) == ("POST", "/machines")]), 1)

    def test_probe_never_starts_and_runs_the_engine_canary_only_when_started(self):
        app = self.stub(machine("stopped"))
        transport = self.transport(app)
        probe = transport.probe(self.host())
        self.assertEqual((probe["machine_state"], probe["engine_canary"]["status"]),
                         ("stopped", "not_run"))
        self.assertEqual(app.machines["m1machine"]["state"], "stopped")
        self.assertEqual(app.execs(), [])
        app.machines["m1machine"]["state"] = "started"
        self.worker_image()
        probe = transport.probe(self.host())
        self.assertEqual(probe["engine_canary"], {"engine": "claude", "status": "healthy",
                                                  "version": "claude 9.9.9 (stub)"})
        self.assertEqual([command[:4] for command in app.execs()], [["python3", "-I", "-B", "-c"]])

    def test_unpinned_or_replaced_image_is_refused(self):
        app = self.stub(machine("started", image=f"registry.fly.io/{APP}@sha256:" + "f" * 64))
        transport = self.transport(app)
        self.assertRefused("fly_exec.image_mismatch", transport.probe, self.host())
        self.assertRefused("fly_exec.image_mismatch", transport.run, self.host(), ["true"])

    def test_empty_image_inspections_recover_with_at_most_three_one_second_waits(self):
        empty = {**machine("stopped"), "config": {}, "image_ref": {}}
        for inspect in ("probe", "diagnose", "ensure_started"):
            for rereads in (1, 2, 3):
                with self.subTest(inspect=inspect, rereads=rereads):
                    waits = []
                    transport = self.transport(self.stub(), engine_canary=None, sleep=waits.append)
                    rows = [empty] * rereads + [machine("started")]
                    with mock.patch.object(transport, "_call", side_effect=rows) as read, \
                            mock.patch.object(transport, "placement_guard", return_value={}):
                        result = getattr(transport, inspect)(self.host(machine="m1machine"))
                    self.assertEqual(waits, [1.0] * rereads)
                    self.assertEqual(read.call_count, rereads + 1)
                    self.assertTrue(all(call.args[1:3] == ("GET", "/machines/m1machine")
                                        for call in read.call_args_list))
                    self.assertEqual(result if inspect == "ensure_started" else result["machine_state"],
                                     "m1machine" if inspect == "ensure_started" else "started")

    def test_empty_images_exhaust_and_nonempty_mismatches_stop_without_more_waits(self):
        empty = {**machine(), "config": {}, "image_ref": {}}
        mismatch = machine(image=f"registry.fly.io/{APP}@sha256:" + "f" * 64)
        for rows, waits_expected in (([empty] * 4, 3), ([mismatch], 0), ([empty, mismatch], 1)):
            with self.subTest(rows=rows):
                waits = []
                transport = self.transport(self.stub(), sleep=waits.append)
                with mock.patch.object(transport, "_call", side_effect=rows) as read:
                    self.assertRefused("fly_exec.image_mismatch", transport.ensure_started,
                                       self.host(machine="m1machine"))
                self.assertEqual(waits, [1.0] * waits_expected)
                self.assertEqual(read.call_count, len(rows))

    def test_machine_image_rebuilds_the_pin_fly_stores_in_image_ref(self):
        from agentos.runner.fly_exec import machine_image
        digest = "sha256:" + "a" * 64
        tag_only = {"config": {"image": "registry.fly.io/app:worker"}, "image_ref": {"digest": digest}}
        self.assertEqual(machine_image(tag_only), f"registry.fly.io/app:worker@{digest}")
        pinned = {"config": {"image": f"registry.fly.io/app@{digest}"}, "image_ref": {"digest": digest}}
        self.assertEqual(machine_image(pinned), f"registry.fly.io/app@{digest}")
        disagree = {"config": {"image": f"registry.fly.io/app@{digest}"},
                    "image_ref": {"digest": "sha256:" + "b" * 64}}
        self.assertNotEqual(machine_image(disagree), f"registry.fly.io/app@{digest}")
        self.assertEqual(machine_image({"config": {"image": "registry.fly.io/app:worker"}}),
                         "registry.fly.io/app:worker")

    def test_two_machines_for_one_host_are_ambiguous(self):
        app = self.stub(machine("stopped"), machine("stopped", machine_id="m2machine"))
        self.assertRefused("fly_exec.machine_ambiguous", self.transport(app).probe, self.host())

    def test_enforced_launch_requires_binding_and_uses_secret_control_transport(self):
        from dataclasses import replace
        from uuid import uuid4
        from agentos.runner import remote
        from agentos.runner.claude_remote import ClaudeRemoteAuthority
        app, host = self.stub(machine("started")), self.host()
        transport = self.transport(app)
        authority = ClaudeRemoteAuthority(host.name, "run-0001", str(uuid4()), b"s" * 32, time.time() + 60)
        request = {**self.request(), "claude_permission": {key: getattr(authority, key) for key in (
            "host_id", "run_id", "session_id", "expires_at")}}
        for missing in (request, remote._ClaudeMissionRequest(request, replace(authority, host_id="other"))):
            with self.assertRaisesRegex(ValueError, "authority_unavailable"):
                transport.launch(host, missing)
        self.assertEqual(app.execs(), [])
        # Keep Machine acquisition/lease and dispatch real; observe only the
        # exec call so a synthetic supervisor never receives a real secret.
        with mock.patch.object(transport, "_exec", return_value={"exit_code": 0, "stdout": "123", "stderr": ""}) as execute, \
                mock.patch.object(transport, "_ensure_repository"):
            location = transport.launch(host, remote._ClaudeMissionRequest(request, authority))
        call = execute.call_args
        self.assertIs(call.kwargs["secret"], True)
        self.assertIn(remote.CLAUDE_LAUNCH_PROGRAM, call.args[2])
        self.assertNotIn(authority.secret.hex(), repr(call.args))
        packet = json.loads(call.kwargs["stdin"])
        self.assertEqual(packet["request"], request)
        self.assertEqual(packet["authority"]["secret"], authority.secret.hex())
        self.assertEqual(location["supervisor_pid"], 123)
        transport._settle_run_lease(host, request["run_dir"], {"status": "cancelled"})

    def test_launch_poll_cancel_round_trip(self):
        app = self.stub(machine("stopped"))
        transport = self.transport(app)
        host, request = self.host(), self.request()
        location = transport.launch(host, request)
        self.assertEqual(location["machine_id"], "m1machine")
        self.assertEqual(location["profile_binding"], "b" * 64)
        self.assertEqual(location["containment"]["mode"], "fly")
        run_dir = Path(request["run_dir"])
        self.assertEqual(json.loads((run_dir / "launch.json").read_text()), request)
        self.assertEqual((run_dir / "launch.json").stat().st_mode & 0o777, 0o600)
        self.assertEqual(int((run_dir / "supervisor.pid").read_text()), location["supervisor_pid"])
        self.assertEqual(transport.poll(host, location)["status"], "running")
        # The detached fake supervisor writes argv.json after launch returns;
        # under a loaded gate that can lag, so wait for the file itself. It
        # writes atomically: a plain write let this read an empty file on
        # the core (2026-11-03, Build 01M6GZH3JN).
        argv_path = run_dir / "argv.json"
        wait_until(argv_path.exists, describe="fake supervisor wrote argv.json")
        argv = json.loads(argv_path.read_text())["argv"]
        self.assertEqual(argv[argv.index("--profile") + 1], "linux-profile-v1")
        transport.cancel(host, location)
        outcome = self.wait_status(transport, host, location, "cancelled")
        self.assertEqual(outcome["run_id"], request["run_id"])

    def test_poll_on_a_stopped_machine_reports_lost(self):
        app = self.stub(machine("started"))
        transport = self.transport(app)
        location = transport.launch(self.host(), self.request())
        app.machines["m1machine"]["state"] = "stopped"
        self.assertEqual(transport.poll(self.host(), location)["status"], "lost")

    def test_launch_without_the_linux_sandbox_seam_is_refused(self):
        app = self.stub(machine("started"))
        transport = self.transport(app, containment=fly_exec.default_containment)
        with mock.patch.object(fly_exec, "CONTAINMENT_SEAM",
                               ("agentos.runner.linux_sandbox", "absent_seam")):
            error = self.assertRefused("fly_exec.containment_unavailable",
                                       transport.launch, self.host(), self.request())
        self.assertEqual(error.leg, "containment_establishment")
        self.assertFalse(any("launch.json" in " ".join(command) for command in app.execs()))

    def test_a_worker_that_cannot_prove_the_linux_cell_gets_no_payload(self):
        # The stub Machine is this host, where the bubblewrap probe fails.
        app = self.stub(machine("started"))
        transport = self.transport(app, containment=fly_exec.default_containment)
        error = self.assertRefused("remote.containment_unproven",
                                   transport.launch, self.host(), self.request())
        self.assertEqual(error.leg, "containment_establishment")
        self.assertFalse(any("launch.json" in " ".join(command) for command in app.execs()))

    def test_engine_outside_the_host_is_refused(self):
        app = self.stub(machine("started"))
        request = {**self.request(), "engine": "codex"}
        self.assertRefused("remote.engine_unsupported", self.transport(app).launch,
                           self.host(), request)


class CancelSignalTest(unittest.TestCase):
    """The cancel signal must be readable by the supervisor it is meant for.

    2026-11-11: a Build stopped for a write outside its paths kept its engine
    running on the Fly worker. The control file was root-owned with mode 0600
    and the contained supervisor, which runs as the run directory's owner,
    could not read it.
    """

    def run_program(self, run_dir):
        with mock.patch.object(sys, "argv", ["-c", str(run_dir)]), \
                mock.patch("os.chown") as chown, mock.patch("os.umask"):
            exec(compile(fly_exec._CANCEL_PROGRAM, "<cancel>", "exec"), {"__name__": "__main__"})
        return chown

    def test_the_control_file_takes_the_run_directory_owner_before_it_appears(self):
        from agentos.runner.remote import _cancel_requested
        with tempfile.TemporaryDirectory() as root:
            run_dir = Path(root)
            owner = run_dir.stat()
            seen = []
            with mock.patch("os.replace", side_effect=lambda src, dst: seen.append((src, dst)) or os.rename(src, dst)):
                chown = self.run_program(run_dir)
            control = run_dir / "control"
            chown.assert_called_once_with(str(control) + ".tmp", owner.st_uid, owner.st_gid)
            self.assertEqual(seen, [(str(control) + ".tmp", str(control))])
            self.assertTrue(_cancel_requested(control))
            self.assertEqual(sorted(path.name for path in run_dir.iterdir()), ["control"])

    def test_a_control_file_the_supervisor_cannot_read_is_no_cancel(self):
        from agentos.runner.remote import _cancel_requested
        with tempfile.TemporaryDirectory() as root:
            control = Path(root) / "control"
            control.write_text('{"action":"cancel"}')
            with mock.patch.object(Path, "read_text", side_effect=PermissionError(13, "Permission denied")):
                self.assertFalse(_cancel_requested(control))


class EnginePinTest(FlyExecCase):
    """A worker runs the image's pinned CLI and reports a self-updated copy."""

    def test_every_self_updating_engine_names_its_volume_copy(self):
        from agentos.runner.fly_exec import VOLUME_ENGINE_COPIES
        self.assertEqual(VOLUME_ENGINE_COPIES, {
            "grok": ".grok/bin/grok", "kimi": ".kimi-code/bin/kimi",
            "opencode": ".opencode/bin/opencode"})

    def kimi(self, app):
        (app.root / "shims" / "kimi").write_text("#!/bin/sh\necho 0.27.0\n")
        (app.root / "shims" / "kimi").chmod(0o755)
        self.worker_image("kimi", "0.27.0")
        return self.host(engines=["kimi"], engine_slots={"kimi": 1})

    def test_a_differing_volume_copy_is_reported_and_never_run(self):
        app = self.stub(machine("started"))
        host = self.kimi(app)
        copy = self.machine_root / "home" / ".kimi-code" / "bin" / "kimi"
        copy.parent.mkdir(parents=True)
        copy.write_text("#!/bin/sh\necho 0.31.0; touch \"$0.ran\"\n")
        copy.chmod(0o755)
        canary = self.transport(app).probe(host)["engine_canary"]
        self.assertEqual((canary["status"], canary["version"]), ("healthy", "0.27.0"))
        self.assertEqual(canary["volume_copy"], {
            "path": f"{self.machine_root}/home/.kimi-code/bin/kimi", "matches_pin": False,
            "used": False, "reason": "fly_exec.engine_volume_copy_ignored"})
        self.assertFalse(Path(str(copy) + ".ran").exists())
        copy.write_bytes((app.root / "shims" / "kimi").read_bytes())
        self.assertNotIn("volume_copy", self.transport(app).probe(host)["engine_canary"])

    def test_a_pinned_binary_off_its_record_is_refused(self):
        app = self.stub(machine("started"))
        host = self.kimi(app)
        (self.machine_root / "agentos-engine-versions.txt").write_text(
            "engine-version kimi: 0.26.0\n")
        self.assertRefused("fly_exec.engine_version_mismatch", self.transport(app).probe, host)


class TransferTest(FlyExecCase):
    def candidate(self):
        git(self.repo, "init", "-q", "-b", "main")
        (self.repo / "README.md").write_text("base\n")
        git(self.repo, "add", "README.md")
        git(self.repo, "commit", "-q", "-m", "base")
        base = git(self.repo, "rev-parse", "HEAD")
        destination = self.tmp / "laptop"
        git(self.tmp, "clone", "-q", str(self.repo), str(destination))
        git(self.repo, "checkout", "-q", "-b", "agentos/run-0001")
        (self.repo / "docs.md").write_text(os.urandom(3000).hex())  # incompressible
        git(self.repo, "add", "docs.md")
        git(self.repo, "commit", "-q", "-m", "candidate")
        head = git(self.repo, "rev-parse", "HEAD")
        return base, head, destination

    def test_candidate_bundle_round_trip_in_chunks(self):
        base, head, destination = self.candidate()
        app = self.stub(machine("started"))
        routing = HostRoutingTransport(ssh=None, fly_factory=lambda: self.transport(app))
        with mock.patch.object(fly_exec, "TRANSFER_CHUNK_BYTES", 512):
            fetched = fetch_candidate(routing, self.host(), str(self.repo), "agentos/run-0001",
                                      base, head, str(destination), "refs/agentos/incoming/run-0001")
        self.assertEqual(fetched, head)
        self.assertEqual(git(destination, "rev-parse", "refs/agentos/incoming/run-0001"), head)
        reads = [command for command in app.execs() if command[2] == fly_exec._READ_PROGRAM]
        self.assertGreater(len(reads), 1)
        self.assertEqual(os.listdir(self.repo / ".agentos-remote" / "transfer"), [])
        self.assertEqual(len(os.listdir(self.repo / ".agentos-remote" / "collected")), 1)

    def test_candidate_bundle_digest_mismatch_is_refused(self):
        base, head, destination = self.candidate()
        app = self.stub(machine("started"))

        def corrupt(command, stdout):
            if command[2] != fly_exec._READ_PROGRAM:
                return stdout
            data = bytearray(base64.b64decode(stdout))
            data[-1] ^= 0xFF
            return base64.b64encode(bytes(data)).decode()

        app.mutate = corrupt
        routing = HostRoutingTransport(ssh=None, fly_factory=lambda: self.transport(app))
        self.assertRefused("fly_exec.transfer_digest_mismatch", fetch_candidate, routing,
                           self.host(), str(self.repo), "agentos/run-0001", base, head,
                           str(destination), "refs/agentos/incoming/run-0001")
        with self.assertRaises(subprocess.CalledProcessError):
            git(destination, "rev-parse", "--verify", "refs/agentos/incoming/run-0001")
        self.assertFalse((self.repo / ".agentos-remote" / "collected").exists())

    def test_candidate_observation_reads_the_run_users_worktree_as_root(self):
        base, _head, _ = self.candidate()
        app = self.stub(machine("started"))
        observed = self.transport(app).observe_candidate(self.host(), str(self.repo), base)
        self.assertEqual(observed["files"], ["docs.md"])
        self.assertEqual(app.execs()[-1][:4], list(fly_exec.ROOT_GIT_OWNER_ENV))

    def test_artifacts_arrive_as_a_verified_tar(self):
        app = self.stub(machine("started"))
        transport = self.transport(app)
        run_dir = self.repo / ".agentos-remote" / "runs" / "run-0001"
        # Scratch never travels (RUN_SCRATCH_DIRS), though alone it exceeds the
        # limit; every evidence file arrives byte-for-byte; links never do.
        for scratch in (RUN_SCRATCH, ()):
            shutil.rmtree(run_dir, ignore_errors=True)
            write_run_tree(run_dir, scratch=scratch)
            os.symlink("/etc/passwd", run_dir / "escape")
            local = self.tmp / f"local-run-{bool(scratch)}"
            with mock.patch.object(fly_exec, "_extract_tar", wraps=fly_exec._extract_tar) as extract:
                result = transport.sync_artifacts(self.host(), str(run_dir), local,
                                                  max_bytes=SCRATCH_EXCEEDED_CAP)
            with tarfile.open(fileobj=io.BytesIO(extract.call_args.args[1])) as archive:
                self.assertEqual(sorted(archive.getnames()), sorted(RUN_EVIDENCE))
            self.assertEqual(tree_files(local), RUN_EVIDENCE)
            self.assertFalse((local / "escape").exists())
            self.assertEqual(result["method"], "fly-exec-tar")
            self.assertEqual(result["bytes"], sum(map(len, RUN_EVIDENCE.values())))

    def test_oversized_evidence_is_refused_naming_its_largest_files_and_no_scratch(self):
        app = self.stub(machine("started"))
        run_dir = write_run_tree(self.repo / ".agentos-remote" / "runs" / "run-0001",
                                 OVERSIZED_EVIDENCE)
        refused = self.assertRefused("remote.artifacts_too_large", self.transport(app).sync_artifacts,
                                     self.host(), str(run_dir), self.tmp / "local",
                                     max_bytes=OVERSIZED_CAP)
        self.assertEqual(refused.detail, OVERSIZED_DETAIL)
        self.assertFalse(any(command[2] == fly_exec._READ_PROGRAM for command in app.execs()))
        self.assertFalse((self.tmp / "local").exists())

    def test_oversize_transfers_are_refused_before_any_bytes_move(self):
        base, head, _ = self.candidate()
        app = self.stub(machine("started"))
        transport = self.transport(app)
        run_dir = self.repo / ".agentos-remote" / "runs" / "run-0001"
        run_dir.mkdir(parents=True)
        (run_dir / "big").write_bytes(b"x" * 4096)
        self.assertRefused("remote.artifacts_too_large", transport.sync_artifacts,
                           self.host(), str(run_dir), self.tmp / "local", max_bytes=100)
        self.assertRefused("remote.candidate_bundle_too_large", transport.read_candidate_bundle,
                           self.host(), str(self.repo), "agentos/run-0001", base, head, limit=10)
        self.assertFalse(any(command[2] == fly_exec._READ_PROGRAM for command in app.execs()))
        self.assertEqual(os.listdir(self.repo / ".agentos-remote" / "transfer"), [])
        with mock.patch.object(fly_exec, "EXEC_STDOUT_MAX_BYTES", 10):
            self.assertRefused("fly_exec.response_too_large", transport.run, self.host(),
                               ["/bin/sh", "-c", "printf '%0100d' 0"])
        calls = len(app.calls)
        with mock.patch.object(fly_exec, "EXEC_STDIN_MAX_BYTES", 64):
            self.assertRefused("fly_exec.payload_too_large", transport.launch,
                               self.host(), self.request())
        self.assertFalse(any(call["path"].endswith("/exec")
                             and call["body"]["command"][2] == fly_exec._STDIN_PROGRAM
                             for call in app.calls[calls:]))


class StdinCarrierTest(unittest.TestCase):
    """The carrier and staging programs, run for real on this host."""

    def test_private_address_comes_from_the_fly_environment(self):
        with mock.patch.dict(os.environ, {"FLY_PRIVATE_IP": "2001:db8::2"}):
            self.assertEqual(FlyExecTransport(state_root="/nonexistent")._private_address, "2001:db8::2")
            self.assertEqual(FlyExecTransport(state_root="/nonexistent", private_address="")._private_address, "")

    ECHO = [sys.executable, "-c", "import sys; sys.stdout.write(sys.stdin.buffer.read().hex()); sys.exit(3)"]

    def run_carried(self, data, *, secret=False, private_ip=None):
        calls = []

        def exec_bounded(host, machine_id, command, **kwargs):
            self.assertLessEqual(fly_exec._body_bytes(command), fly_exec.EXEC_BODY_MAX_BYTES)
            calls.append(command)
            done = subprocess.run(command, capture_output=True, text=True, timeout=30)
            return {"exit_code": done.returncode, "stdout": done.stdout, "stderr": done.stderr}
        transport = SimpleNamespace(_exec_bounded=exec_bounded, remaining=lambda seconds=0: 30,
                                    _refused=lambda code, *args, **kwargs: RuntimeError(code),
                                    _private_address=private_ip or "")
        transport._push = lambda *args: FlyExecTransport._push(transport, *args)
        command = FlyExecTransport._carry_stdin(
            transport, SimpleNamespace(name="fly-claude"), "m1", self.ECHO, data,
            secret=secret, leg="transfer")
        calls.append(command)
        done = subprocess.run(command, capture_output=True, text=True, timeout=30)
        return calls, done

    def test_small_input_travels_inline(self):
        calls, done = self.run_carried("hello \u00e9\n")
        self.assertEqual((done.returncode, bytes.fromhex(done.stdout)), (3, "hello \u00e9\n".encode()))
        self.assertEqual(len(calls), 1)

    def test_large_input_is_staged_in_exec_sized_pieces(self):
        data = os.urandom(40 * 1024).hex()
        calls, done = self.run_carried(data)
        self.assertEqual((done.returncode, bytes.fromhex(done.stdout)), (3, data.encode()))
        programs = [command[2] for command in calls[:-1]]
        self.assertEqual(programs[0], fly_exec._STAGE_PROGRAM)
        self.assertGreater(programs.count(fly_exec._APPEND_PROGRAM), 5)
        self.assertEqual(programs[-1], fly_exec._CHECK_PROGRAM)
        self.assertFalse(Path(calls[-1][3]).exists())

    def test_large_input_is_downloaded_over_the_private_network(self):
        data = os.urandom(200 * 1024).hex()
        calls, done = self.run_carried(data, private_ip="::1")
        self.assertEqual((done.returncode, bytes.fromhex(done.stdout)), (3, data.encode()))
        self.assertEqual([command[2] for command in calls[:-1]],
                         [fly_exec._STAGE_PROGRAM, fly_exec._DOWNLOAD_PROGRAM])
        self.assertTrue(calls[1][3].startswith("http://[::1]:"))

    def test_a_changed_download_is_refused_and_deleted(self):
        staged = Path(tempfile.mkdtemp()) / "staged"
        staged.write_bytes(b"")
        with fly_exec._serve_once("::1", b"other bytes") as url:
            done = subprocess.run(["python3", "-c", fly_exec._DOWNLOAD_PROGRAM, url, str(staged),
                                   hashlib.sha256(b"expected").hexdigest(), "11"], timeout=30)
        self.assertEqual(done.returncode, 65)
        self.assertFalse(staged.exists())

    def test_secret_travels_only_under_a_one_time_pad(self):
        secret = "ghs_" + "s3cret" * 6 + "\n"
        calls, done = self.run_carried(secret, secret=True)
        self.assertEqual((done.returncode, bytes.fromhex(done.stdout)), (3, secret.encode()))
        self.assertEqual(calls[0][2], fly_exec._PAD_PROGRAM)
        sent = base64.b64decode(calls[-1][5])
        self.assertEqual(len(sent), len(secret))
        self.assertNotIn(b"s3cret", sent)
        self.assertFalse(any("s3cret" in part for part in calls[-1]))
        self.assertFalse(Path(calls[-1][4]).exists())


class GuardTest(FlyExecCase):
    def test_disabled_by_policy_refuses_before_any_api_call(self):
        self.policy[fly_exec.ENABLED_KEY] = False
        app = self.stub(machine("stopped"))
        transport = self.transport(app)
        self.assertRefused("fly_exec.disabled", transport.probe, self.host())
        self.assertRefused("fly_exec.disabled", transport.launch, self.host(), self.request())
        self.assertEqual(app.calls, [])
        self.assertRefused("fly_exec.disabled", transport.run, self.host(), ["true"])
        self.assertEqual(app.machines["m1machine"]["state"], "stopped")

    def test_daily_machine_minutes_ceiling_refuses_new_placement(self):
        ledger = MachineMinutesLedger(self.state / fly_exec.USAGE_FILENAME, lambda: self.now)
        day_start = NOW - NOW % 86400
        ledger._write([{"app": APP, "machine": "old", "start": day_start + 10, "end": day_start + 10 + 7200}])
        app = self.stub(machine("stopped"))
        transport = self.transport(app)
        error = self.assertRefused("fly_exec.cost_ceiling", transport.probe, self.host())
        self.assertIn("120 Machine-minutes", error.detail)
        self.assertRefused("fly_exec.cost_ceiling", transport.run, self.host(), ["true"])
        self.assertEqual(app.machines["m1machine"]["state"], "stopped")
        # Yesterday's minutes do not count against today.
        ledger._write([{"app": APP, "machine": "old", "start": day_start - 9000, "end": day_start - 1}])
        self.assertEqual(transport.probe(self.host())["machine_minutes_today"], 0.0)
        # An open interval counts up to now.
        ledger._write([{"app": APP, "machine": "old", "start": NOW - 121 * 60, "end": None}])
        self.assertRefused("fly_exec.cost_ceiling", transport.probe, self.host())
        self.policy[fly_exec.MINUTES_KEY] = 0
        ledger._write([])
        self.assertRefused("fly_exec.cost_ceiling", transport.probe, self.host())

    def test_running_work_is_still_observed_at_the_ceiling(self):
        app = self.stub(machine("started"))
        transport = self.transport(app)
        location = transport.launch(self.host(), self.request())
        self.policy[fly_exec.MINUTES_KEY] = 0
        self.assertEqual(transport.poll(self.host(), location)["status"], "running")
        transport.cancel(self.host(), location)
        self.wait_status(transport, self.host(), location, "cancelled")

    def test_poll_preview_reads_only_bounded_regular_output(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary); engine = root / 'engine'; engine.mkdir()
            output = engine / 'stdout'
            output.write_text('x' * 100000 + '\n{"type":"result","result":"visible"}\n')
            launcher = subprocess.Popen([sys.executable, '-c',
                'import sys; print("ready", flush=True); sys.stdin.read()',
                '-m', 'agentos.runner.remote', 'launch', str(root / 'launch.json')],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
            def reap():
                launcher.kill(); launcher.communicate(timeout=5)
            self.addCleanup(reap)
            self.assertEqual(launcher.stdout.readline().strip(), 'ready')
            def poll():
                result = subprocess.run([sys.executable, '-c', fly_exec._POLL_PROGRAM,
                    str(root), str(launcher.pid)], capture_output=True, text=True, check=True)
                return json.loads(result.stdout)
            first = poll()
            self.assertEqual(first['status'], 'running')
            preview = first['stream_preview']
            self.assertLessEqual(len(preview['stdout_tail'].encode()), 96000)
            self.assertIn('visible', preview['stdout_tail'])
            self.assertEqual(preview['bytes'], output.stat().st_size)
            self.assertEqual(poll()['stream_preview']['last_output_at'], preview['last_output_at'])
            output.unlink(); output.symlink_to(root / 'private')
            (root / 'private').write_text('must not escape')
            self.assertIsNone(poll()['stream_preview']['stdout_tail'])
            output.unlink(); engine.rmdir(); engine.symlink_to(root)
            (root / 'stdout').write_text('must not follow parent links')
            self.assertIsNone(poll()['stream_preview']['stdout_tail'])
            (root / 'outcome').write_text('{"status":"succeeded"}')
            self.assertEqual(poll(), {'status': 'succeeded'})

    def test_unreadable_ledger_refuses_placement(self):
        (self.state / fly_exec.USAGE_FILENAME).write_text("{not json")
        app = self.stub(machine("stopped"))
        self.assertRefused("fly_exec.cost_ledger_unreadable", self.transport(app).probe, self.host())

    def test_missing_token_is_a_typed_refusal(self):
        app = self.stub(machine("stopped"))
        transport = self.transport(app, token=None)
        self.assertRefused("fly_exec.token_unavailable", transport.run, self.host(), ["true"])
        (self.state / fly_exec.TOKEN_FILENAME).write_text(TOKEN + "\n")
        self.assertEqual(self.transport(app, token=None).run(
            self.host(), ["/bin/sh", "-c", "printf ok"])["stdout"], "ok")

    def test_a_rotated_token_file_takes_effect_without_a_restart(self):
        app = self.stub(machine("stopped"))
        (self.state / fly_exec.TOKEN_FILENAME).write_text("revoked-token\n")
        transport = self.transport(app, token=None)
        self.assertRefused("fly_exec.api_failed", transport.probe, self.host())
        (self.state / fly_exec.TOKEN_FILENAME).write_text(TOKEN + "\n")
        self.assertEqual(transport.run(self.host(), ["/bin/sh", "-c", "printf ok"])["stdout"], "ok")
        self.assertEqual(app.calls[-1]["authorization"], f"Bearer {TOKEN}")

    def test_token_never_reaches_an_argv_body_or_error(self):
        app = self.stub(machine("stopped"))
        transport = self.transport(app)
        location = transport.launch(self.host(), self.request())
        transport.cancel(self.host(), location)
        self.wait_status(transport, self.host(), location, "cancelled")
        app.fail_next = (500, f'{{"error":"bad token {TOKEN}","auth":"Bearer {TOKEN}"}}')
        error = self.assertRefused("fly_exec.api_failed", transport.probe, self.host())
        self.assertNotIn(TOKEN, str(error))
        self.assertNotIn(TOKEN, json.dumps(error.failure.to_evidence()))
        app.fail_next = (200, json.dumps({"exit_code": 3, "stdout": "", "stderr": f"token={TOKEN}"}))
        error = self.assertRefused("remote.command_failed", transport.run, self.host(), ["false"])
        self.assertNotIn(TOKEN, json.dumps(error.failure.to_evidence()))
        self.assertTrue(app.calls)
        for call in app.calls:
            self.assertEqual(call["authorization"], f"Bearer {TOKEN}")
            self.assertNotIn(TOKEN, json.dumps(call["body"]))
            self.assertNotIn(TOKEN, call["path"])
        for command in app.execs():
            self.assertFalse(any(TOKEN in part for part in command))
        self.assertNotIn(TOKEN, json.dumps(app.env))


class ExecReadyTest(FlyExecCase):
    def test_start_waits_for_exec_to_accept_commands(self):
        app = self.stub(machine("stopped"))
        refusals = {"left": 2}
        real = app.http

        def http(method, url, body, headers, *, timeout=60):
            if url.endswith("/exec") and refusals["left"]:
                refusals["left"] -= 1
                return 409, '{"error":"aborted: machine still attempting to start"}'
            return real(method, url, body, headers, timeout=timeout)
        transport = self.transport(app, http=http)
        self.assertEqual(transport.ensure_started(self.host()), "m1machine")
        self.assertEqual(refusals["left"], 0)
        self.assertEqual(app.execs()[-1], ["true"])


    def test_start_race_with_another_caller_is_not_a_failure(self):
        # 2026-10-13: two planning jobs raced for one worker; the second's
        # start call got 409 "still attempting to start" and failed the job.
        app = self.stub(machine("stopped"))
        real = app.http

        def http(method, url, body, headers, *, timeout=60):
            if url.endswith("/start"):
                app.machines["m1machine"]["state"] = "started"  # the other caller's start lands
                return 409, '{"error":"aborted: machine still attempting to start"}'
            return real(method, url, body, headers, timeout=timeout)
        transport = self.transport(app, http=http)
        self.assertEqual(transport.ensure_started(self.host()), "m1machine")
        self.assertEqual(app.execs()[-1], ["true"])
        app.fail_next = (409, '{"error":"some other conflict"}')
        app.machines["m1machine"]["state"] = "stopped"
        self.assertRefused("fly_exec.api_failed", self.transport(app).ensure_started, self.host())


class RootBytecodeTest(unittest.TestCase):
    def test_every_child_python_a_worker_program_starts_skips_bytecode(self):
        # Worker programs run as root, often after os.umask(0o077), and -I
        # ignores PYTHONDONTWRITEBYTECODE: a child without -B left stdlib .pyc
        # files only root could read, and the run's checks failed (2026-11-07).
        programs = {name: value for name, value in vars(fly_exec).items()
                    if name.endswith("_PROGRAM") and isinstance(value, str)}
        children = [(name, match.group(0)) for name, text in programs.items()
                    for match in re.finditer(r"\['python3'(?:,'-[A-Za-z]+')*", text)]
        self.assertIn("_FETCH_START_PROGRAM", {name for name, _ in children})
        self.assertEqual([(name, argv) for name, argv in children if "'-B'" not in argv], [])


class IdleStopTest(FlyExecCase):
    def setUp(self):
        super().setUp()
        # The idle probe runs on this host here. Never let it read the host's
        # real Oracle turn folders: a Fly worker that runs these tests has some
        # (2026-11-03, Build 01M6H95C0V: seven idle tests reported busy).
        patcher = mock.patch.object(fly_exec, "ORACLE_TURN_PREFIX", str(self.tmp / "no-oracle-turns-"))
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_an_idle_machine_with_a_filling_volume_is_housekept_before_it_stops(self):
        app = self.stub(machine("started"))
        transport = self.transport(app)
        host = self.host()
        (self.repo / ".agentos-remote").mkdir(exist_ok=True)
        transport.run(host, ["true"])
        self.now += fly_exec.IDLE_GRACE_SECONDS + 1
        # Plenty of room: the Machine just stops.
        with mock.patch.object(fly_exec, "IDLE_HOUSEKEEPING_FREE_FRACTION", 0.0):
            report = transport.stop_idle([host])
        self.assertEqual(report[0]["action"], "stopped")
        self.assertNotIn("housekept", report[0])
        self.assertEqual(sum(fly_exec._HOUSEKEEPING_START_PROGRAM in call for call in app.execs()), 0)
        # A volume more than half full is housekept first, then the Machine stops.
        app.machines["m1machine"]["state"] = "started"
        transport.run(host, ["true"])
        self.now += fly_exec.IDLE_GRACE_SECONDS + 1
        with mock.patch.object(fly_exec, "IDLE_HOUSEKEEPING_FREE_FRACTION", 1.0):
            report = transport.stop_idle([host])
        self.assertEqual(report[0]["action"], "stopped", report)
        self.assertIn("free_after", report[0]["housekept"], report)
        self.assertEqual(sum(fly_exec._HOUSEKEEPING_START_PROGRAM in call for call in app.execs()), 1)
        self.assertEqual(app.machines["m1machine"]["state"], "stopped")

    def test_idle_machine_stops_after_the_grace_period(self):
        app = self.stub(machine("started"))
        transport = self.transport(app)
        host = self.host()
        transport.run(host, ["true"])
        self.assertEqual(transport.stop_idle([host]),
                         [{"host": "fly-claude", "action": "kept", "reason": "recent_activity"}])
        self.now += fly_exec.IDLE_GRACE_SECONDS + 1
        report = transport.stop_idle([host])
        self.assertEqual(report[0]["action"], "stopped")
        self.assertEqual(app.machines["m1machine"]["state"], "stopped")
        ledger = json.loads((self.state / fly_exec.USAGE_FILENAME).read_text())
        self.assertEqual(ledger["intervals"][0]["end"], self.now)

    def test_live_supervisor_and_uncollected_candidate_keep_the_machine(self):
        app = self.stub(machine("started"))
        transport = self.transport(app)
        host = self.host()
        location = transport.launch(host, self.request())
        self.now += fly_exec.IDLE_GRACE_SECONDS + 1
        self.assertEqual(transport.stop_idle([host])[0]["reason"], "busy")
        (Path(location["run_dir"]) / "finish").write_text("")
        self.wait_status(transport, host, location, "succeeded")
        self.now += fly_exec.IDLE_GRACE_SECONDS + 1
        self.assertEqual(transport.stop_idle([host])[0]["reason"], "busy")
        collected = self.repo / ".agentos-remote" / "collected"
        collected.mkdir()
        (collected / hashlib.sha256(b"agentos/run-0001").hexdigest()).write_text("")
        self.assertEqual(transport.stop_idle([host])[0]["action"], "stopped")

    def test_a_live_run_under_a_per_repository_root_keeps_the_machine(self):
        # 2026-11-07: runs under <parent>/repositories/<owner>/<name> were invisible to
        # the idle check, so fly-claude-2 and fly-codex-2 were stopped mid-Build.
        app = self.stub(machine("started"))
        transport = self.transport(app)
        host = self.host()
        run = self.repo.parent / "repositories" / "owner" / "name" / ".agentos-remote" / "runs" / "run-0002"
        run.mkdir(parents=True)
        (run / "launch.json").write_text('{"branch": "agentos/run-0002"}')
        (run / "supervisor.pid").write_text(str(os.getpid()))
        self.now += fly_exec.IDLE_GRACE_SECONDS + 1
        self.assertEqual(transport.stop_idle([host])[0]["reason"], "busy")
        (run / "supervisor.pid").write_text("999999999")
        self.assertEqual(transport.stop_idle([host])[0]["action"], "stopped")

    def test_live_planning_turn_keeps_the_machine(self):
        app = self.stub(machine("started"))
        transport = self.transport(app)
        host = self.host()
        prefix = str(self.tmp / "agentos-oracle-")
        Path(prefix + "sessions").mkdir()
        turn = Path(prefix + "0123456789abcdef" * 2)
        turn.mkdir()
        self.now += fly_exec.IDLE_GRACE_SECONDS + 1
        with mock.patch.object(fly_exec, "ORACLE_TURN_PREFIX", prefix):
            self.assertEqual(transport.stop_idle([host])[0]["reason"], "busy")
            os.utime(turn, (time.time() - fly_exec.TURN_LIVE_SECONDS - 1,) * 2)
            self.assertEqual(transport.stop_idle([host])[0]["action"], "stopped")
        app.machines["m1machine"]["state"] = "started"
        os.utime(turn)
        status = turn / "status.json"
        status.write_text('{"exit_code": 0}')
        with mock.patch.object(fly_exec, "ORACLE_TURN_PREFIX", prefix):
            # A turn that just finished keeps the Machine: the next hop of
            # the same planning reply resumes its session from this disk.
            self.assertEqual(transport.stop_idle([host])[0]["reason"], "busy")
            os.utime(status, (time.time() - fly_exec.TURN_RESUME_SECONDS - 1,) * 2)
            self.assertEqual(transport.stop_idle([host])[0]["action"], "stopped")

    def idle_host(self, app, *, fail=None):
        """A transport whose stub fails the first call whose path ends with ``fail``,
        and records whether the host lease is held at each stop call."""
        from agentos.runner.host_lease import HostLease
        stops = []

        def http(method, url, body, headers, *, timeout=60):
            nonlocal fail
            if url.endswith("/stop"):
                stops.append(HostLease.held(self.state, "fly-claude"))
            if fail is not None and url.endswith(fail):
                fail = None
                return 400, '{"error":"refused"}'
            return app.http(method, url, body, headers, timeout=timeout)

        transport = self.transport(app, http=http)
        self.now += fly_exec.IDLE_GRACE_SECONDS + 1
        return transport, self.host(), stops

    def test_stop_holds_the_host_lease_so_a_launch_cannot_land_on_a_stopping_machine(self):
        from agentos.runner.host_lease import HostLease
        app = self.stub(machine("started"))
        transport, host, stops = self.idle_host(app)
        self.assertEqual(transport.stop_idle([host])[0]["action"], "stopped")
        self.assertEqual(stops, [True])
        self.assertFalse(HostLease.held(self.state, host.name))

    def test_a_held_host_lease_keeps_the_machine_without_a_stop_call(self):
        from agentos.runner.host_lease import HostLease
        app = self.stub(machine("started"))
        transport, host, stops = self.idle_host(app)
        other = HostLease(self.state, host.name)
        self.assertTrue(other.acquire(0))
        self.addCleanup(other.release)
        self.assertEqual(transport.stop_idle([host]),
                         [{"host": host.name, "action": "kept", "reason": "busy"}])
        self.assertEqual(stops, [])
        self.assertFalse([call for call in app.calls if call["path"].endswith("/stop")])
        self.assertEqual(app.machines["m1machine"]["state"], "started")

    def test_a_failed_probe_or_stop_releases_the_host_lease(self):
        from agentos.runner.host_lease import HostLease
        for fail in ("/exec", "/stop"):
            with self.subTest(fail=fail):
                app = self.stub(machine("started"))
                transport, host, stops = self.idle_host(app, fail=fail)
                report = transport.stop_idle([host])
                self.assertEqual(report[0]["action"], "error", report)
                self.assertEqual(report[0]["host"], host.name)
                # The refused API call surfaces as a RemoteError's code.
                self.assertEqual(report[0]["reason"], "fly_exec.api_failed")
                self.assertEqual(stops, [] if fail == "/exec" else [True])
                self.assertFalse(HostLease.held(self.state, host.name))
                self.assertEqual(app.machines["m1machine"]["state"], "started")

    def test_housekeeping_tick_reads_the_live_registry(self):
        app = self.stub(machine("started"))
        (self.state / "hosts.json").write_text(json.dumps({"hosts": [fly_entry(self.repo)]}))
        routing = HostRoutingTransport(ssh=None, fly_factory=lambda: self.transport(app))
        service = SimpleNamespace(remote_transport=routing, state_root=self.state)
        self.assertEqual(stop_idle_hosts(service)[0]["reason"], "recent_activity")
        self.now += fly_exec.IDLE_GRACE_SECONDS + 1
        self.assertEqual(stop_idle_hosts(service)[0]["action"], "stopped")
        self.assertEqual(stop_idle_hosts(SimpleNamespace()), [])


GITHUB_ORIGIN = "git@github.com:owner/repo.git"
FETCH_URL = "https://github.com/owner/repo.git"


class RepositoryAccessTest(FlyExecCase):
    """The worker fetches from a bundle of the core's checkout; it holds no Git credential."""

    def upstream(self):
        upstream = self.tmp / "upstream"
        upstream.mkdir()
        git(upstream, "init", "-q", "-b", "main")
        (upstream / "README.md").write_text("base\n")
        git(upstream, "add", "README.md")
        git(upstream, "commit", "-q", "-m", "base")
        return upstream, git(upstream, "rev-parse", "HEAD")

    def checkout(self, transport, base, *, bundle, **overrides):
        remote = f"{self.repo}/.agentos-remote"
        facts = dict(origin=GITHUB_ORIGIN, base_commit=base, branch="agentos/run-0001",
                     worktree=f"{remote}/worktrees/run-0001", remote_state=remote, bundle=bundle)
        facts.update(overrides)
        return transport.prepare_checkout(self.host(), **facts)

    def staged_files(self):
        return glob.glob(os.path.join(tempfile.gettempdir(), "agentos-stage-*"))

    def test_checkout_holds_the_host_lease_through_start_transfer_and_worktree_add(self):
        from agentos.runner.host_lease import HostLease
        upstream, base = self.upstream()
        app = self.stub(machine("stopped"))
        host = self.host()

        def http(*args, **kwargs):
            self.assertTrue(HostLease.held(self.state, host.name))
            return app.http(*args, **kwargs)

        def bundle(held):
            self.assertTrue(HostLease.held(self.state, host.name))
            return fly_exec.repository_bundle(str(upstream), base, exclude=held)

        result = self.checkout(self.transport(app, http=http), base, bundle=bundle)
        self.assertEqual(result["exit_code"], 0)
        self.assertTrue(any(call["path"].endswith("/start") for call in app.calls))
        self.assertIn("git worktree add", " ".join(app.execs()[-1]))
        self.assertFalse(HostLease.held(self.state, host.name))

    def test_checkout_releases_the_host_lease_when_start_or_transfer_raises(self):
        from agentos.runner.host_lease import HostLease
        _upstream, base = self.upstream()
        host = self.host()
        for failure in ("start", "fetch"):
            with self.subTest(failure=failure):
                app = self.stub(machine("stopped"))

                def http(method, url, body, headers, **kwargs):
                    self.assertTrue(HostLease.held(self.state, host.name))
                    if failure == "start" and url.endswith("/start"):
                        return 400, '{"error":"start refused"}'
                    return app.http(method, url, body, headers, **kwargs)

                code = "fly_exec.api_failed" if failure == "start" else "fly_exec.fetch_failed"
                self.assertRefused(code, self.checkout, self.transport(app, http=http), base,
                                   bundle=b"not a git bundle")
                self.assertFalse(HostLease.held(self.state, host.name))

    def test_idle_stop_keeps_the_machine_busy_during_checkout_transfer(self):
        upstream, base = self.upstream()
        app = self.stub(machine("stopped"))
        transfer = self.transport(app)
        idle = self.transport(app)
        host = self.host()
        reports = []

        def bundle(held):
            self.now += fly_exec.IDLE_GRACE_SECONDS + 1
            reports.extend(idle.stop_idle([host]))
            return fly_exec.repository_bundle(str(upstream), base, exclude=held)

        self.checkout(transfer, base, bundle=bundle)
        self.assertEqual(reports, [{"host": host.name, "action": "kept", "reason": "busy"}])
        self.assertFalse(any(call["path"].endswith("/stop") for call in app.calls))
        self.assertEqual(app.machines["m1machine"]["state"], "started")

    def test_checkout_refuses_a_busy_host_after_the_launch_lease_wait_without_api_calls(self):
        from agentos.runner.host_lease import HostLease, LAUNCH_LEASE_WAIT_SECONDS
        app = self.stub(machine("stopped"))
        transport = self.transport(app)
        host = self.host()
        other = HostLease(self.state, host.name)
        self.assertTrue(other.acquire(0))
        self.addCleanup(other.release)
        started = self.elapsed
        refused = self.assertRefused("fly_exec.host_busy", self.checkout, transport, "c" * 40,
                                     bundle=b"unused")
        self.assertEqual(refused.failure.leg, "transfer")
        self.assertEqual(self.elapsed - started, LAUNCH_LEASE_WAIT_SECONDS)
        self.assertEqual(app.calls, [])
        self.assertEqual(app.machines["m1machine"]["state"], "stopped")
        self.assertTrue(other.held_by_me)

    def test_bundle_fetch_and_worktree_in_bounded_exec_calls(self):
        upstream, base = self.upstream()
        before = set(self.staged_files())
        app = self.stub(machine("started"))
        self.checkout(self.transport(app), base, bundle=fly_exec.repository_bundle(str(upstream), base))
        worktree = self.repo / ".agentos-remote" / "worktrees" / "run-0001"
        self.assertEqual(git(worktree, "rev-parse", "HEAD"), base)
        self.assertEqual(git(self.repo, "config", "--get", "remote.origin.url"), FETCH_URL)
        execs = [call["body"] for call in app.calls if call["path"].endswith("/exec")]
        self.assertTrue(all(body["timeout"] <= fly_exec.EXEC_TIMEOUT_MAX_SECONDS for body in execs))
        self.assertEqual(set(self.staged_files()), before)

    def test_later_transfers_send_only_what_the_worker_lacks(self):
        # Every run sent the whole history and each fetch left a full pack:
        # 31 packs, 4.5 GB on the Brain's worker (idea 01M5XABYHT).
        upstream, first = self.upstream()
        app = self.stub(machine("started"))
        transport = self.transport(app)
        built = []

        def bundle(held):
            built.append(list(held))
            return fly_exec.repository_bundle(str(upstream), self.base, exclude=held)

        self.base = first
        self.checkout(transport, first, bundle=bundle)
        self.assertEqual(built, [[]])
        (upstream / "README.md").write_text("second\n")
        git(upstream, "commit", "-qam", "second")
        self.base = second = git(upstream, "rev-parse", "HEAD")
        self.checkout(transport, second, bundle=bundle, branch="agentos/run-0002",
                      worktree=f"{self.repo}/.agentos-remote/worktrees/run-0002")
        self.assertEqual(built[1], [first])
        incremental = fly_exec.repository_bundle(str(upstream), second, exclude=[first])
        staged = self.tmp / "incremental.bundle"
        staged.write_bytes(incremental)
        self.assertIn(first, git(upstream, "bundle", "verify", str(staged)))
        self.assertLess(len(incremental), len(fly_exec.repository_bundle(str(upstream), second)))
        worktree = self.repo / ".agentos-remote" / "worktrees" / "run-0002"
        self.assertEqual(git(worktree, "rev-parse", "HEAD"), second)
        # The same base again: the worker holds it, so nothing is built or sent.
        self.checkout(transport, second, bundle=bundle, branch="agentos/run-0003",
                      worktree=f"{self.repo}/.agentos-remote/worktrees/run-0003")
        self.assertEqual(len(built), 2)

    def test_a_named_commit_the_worker_lacks_is_sent_even_when_it_holds_the_base(self):
        # 01M67W003Y (2026-10-31): a re-plan named a retained candidate made on
        # another worker; this one held the base, got no bundle, and failed.
        upstream, base = self.upstream()
        app = self.stub(machine("started"))
        transport = self.transport(app)
        self.checkout(transport, base, bundle=fly_exec.repository_bundle(str(upstream), base))
        git(upstream, "checkout", "-q", "-b", "candidate")
        (upstream / "README.md").write_text("candidate\n")
        git(upstream, "commit", "-qam", "candidate")
        candidate = git(upstream, "rev-parse", "HEAD")
        git(upstream, "checkout", "-q", "-")
        mission = {"goal": f"Start from the retained candidate {candidate} and keep its code.",
                   "included_scope": [f"unknown {'e' * 40}"]}
        required = fly_exec.named_commits(str(upstream), mission, base)
        self.assertEqual(required, (candidate,), "only commits the core holds, never the base")
        self.assertEqual(fly_exec.named_commits(str(upstream), {"goal": f"base {base}"}, base), ())
        built = []

        def bundle(held):
            built.append(list(held))
            return fly_exec.repository_bundle(str(upstream), base, exclude=held)

        self.checkout(transport, base, bundle=bundle, required=required, branch="agentos/run-0002",
                      worktree=f"{self.repo}/.agentos-remote/worktrees/run-0002")
        self.assertEqual(len(built), 1, "the missing candidate forces one incremental bundle")
        self.assertEqual(git(self.repo, "cat-file", "-t", candidate), "commit")

    def test_a_failed_incremental_fetch_retries_once_with_the_full_bundle(self):
        upstream, first = self.upstream()
        app = self.stub(machine("started"))
        transport = self.transport(app)
        self.checkout(transport, first, bundle=fly_exec.repository_bundle(str(upstream), first))
        (upstream / "README.md").write_text("second\n")
        git(upstream, "commit", "-qam", "second")
        second = git(upstream, "rev-parse", "HEAD")
        built = []

        def bundle(held):
            built.append(list(held))
            return b"not a bundle" if held else fly_exec.repository_bundle(str(upstream), second)

        self.checkout(transport, second, bundle=bundle, branch="agentos/run-0002",
                      worktree=f"{self.repo}/.agentos-remote/worktrees/run-0002")
        self.assertEqual(built, [[first], []])
        worktree = self.repo / ".agentos-remote" / "worktrees" / "run-0002"
        self.assertEqual(git(worktree, "rev-parse", "HEAD"), second)

    def test_unknown_exclusions_fall_back_to_the_full_bundle(self):
        upstream, base = self.upstream()
        full = fly_exec.repository_bundle(str(upstream), base)
        self.assertEqual(fly_exec.repository_bundle(str(upstream), base, exclude=["f" * 40, "x"]), full)

    def test_absent_repository_is_created_with_the_credential_free_origin(self):
        app = self.stub(machine("started"))
        self.repo.rmdir()
        # A restrictive exec umask once made the fresh repository and its
        # parents 0700, unreachable for the run user (2026-10-13).
        previous = os.umask(0o077)
        try:
            self.transport(app)._ensure_repository(self.host(), "m1machine", FETCH_URL)
        finally:
            os.umask(previous)
        for path in (self.repo, self.repo.parent):
            self.assertEqual(path.stat().st_mode & 0o055, 0o055, path)
        self.assertEqual(git(self.repo, "config", "--get", "remote.origin.url"), FETCH_URL)
        self.transport(app)._ensure_repository(self.host(), "m1machine")
        self.assertRefused("fly_exec.repository_origin_mismatch",
                           self.transport(app)._ensure_repository, self.host(), "m1machine",
                           "https://github.com/other/repo.git")

    def test_launch_creates_the_repository_for_a_canary(self):
        app = self.stub(machine("started"))
        self.repo.rmdir()
        self.transport(app).launch(self.host(), self.request())
        self.assertTrue((self.repo / ".git").is_dir())

    def test_existing_git_objects_become_readable_without_opening_control_files(self):
        app = self.stub(machine("started"))
        transport = self.transport(app)
        transport._ensure_repository(self.host(), "m1machine", FETCH_URL)
        source = self.tmp / "fixture-source"
        source.write_text("repository content\n")
        digest = git(self.repo, "hash-object", "-w", str(source))
        obj = self.repo / ".git" / "objects" / digest[:2] / digest[2:]
        os.chmod(obj, 0o400)
        os.chmod(obj.parent, 0o700)
        os.chmod(self.repo / ".git", 0o700)
        private_git = self.repo / ".git" / "worktrees" / "other-run"
        private_git.mkdir(parents=True)
        os.chmod(private_git.parent, 0o700)
        os.chmod(private_git, 0o700)
        control = self.repo / ".agentos-remote" / "private" / "launch.json"
        control.parent.mkdir(parents=True)
        control.write_text("private fixture\n")
        os.chmod(control, 0o600)
        transport._ensure_repository(self.host(), "m1machine", FETCH_URL)
        self.assertEqual(obj.stat().st_mode & 0o044, 0o044)
        self.assertEqual(obj.parent.stat().st_mode & 0o055, 0o055)
        self.assertEqual((self.repo / ".git").stat().st_mode & 0o055, 0o055)
        self.assertEqual(private_git.parent.stat().st_mode & 0o055, 0o055)
        self.assertEqual(private_git.stat().st_mode & 0o777, 0o700)
        self.assertEqual(obj.stat().st_mode & 0o022, 0)
        self.assertEqual(control.stat().st_mode & 0o777, 0o600)

    def test_private_fetch_umask_keeps_new_git_objects_and_refs_readable(self):
        upstream, base = self.upstream()
        app = self.stub(machine("started"))
        previous = os.umask(0o077)
        try:
            self.checkout(self.transport(app), base, bundle=fly_exec.repository_bundle(str(upstream), base))
        finally:
            os.umask(previous)
        objects = self.repo / ".git" / "objects"
        for path in [*objects.glob("[0-9a-f][0-9a-f]/*"), *objects.glob("pack/*.pack"),
                     self.repo / ".git" / "refs" / "heads" / "agentos" / "run-0001"]:
            self.assertEqual(path.stat().st_mode & 0o044, 0o044, path)
            self.assertEqual(path.stat().st_mode & 0o022, 0, path)

    def test_git_metadata_symlink_cannot_open_a_private_file(self):
        app = self.stub(machine("started"))
        transport = self.transport(app)
        transport._ensure_repository(self.host(), "m1machine", FETCH_URL)
        secret = self.tmp / "private-credential"
        secret.write_text("private fixture\n")
        os.chmod(secret, 0o600)
        link = self.repo / ".git" / "objects" / "unsafe-link"
        link.symlink_to(secret)
        self.assertRefused("remote.command_failed", transport._ensure_repository,
                           self.host(), "m1machine", FETCH_URL)
        self.assertEqual(secret.stat().st_mode & 0o777, 0o600)
        self.assertTrue(link.is_symlink())

    def test_low_volume_reclaims_settled_runs_and_repacks_before_refusing(self):
        """Every run's fetch leaves its own pack and a failed run leaves its
        worktree, so a worker fills up over weeks; under the floor the
        Machine housekeeps itself before the placement is refused."""
        upstream, base = self.upstream()
        app = self.stub(machine("started"))
        self.checkout(self.transport(app), base, bundle=fly_exec.repository_bundle(str(upstream), base))
        git(upstream, "commit", "-q", "--allow-empty", "-m", "more")
        head = git(upstream, "rev-parse", "HEAD")
        remote = self.repo / ".agentos-remote"
        self.checkout(self.transport(app), head, bundle=fly_exec.repository_bundle(str(upstream), head),
                      branch="agentos/run-0002", worktree=f"{remote}/worktrees/run-0002")
        settled, live = remote / "runs" / "run-0001", remote / "runs" / "run-0002"
        settled.mkdir(parents=True)
        (settled / "outcome").write_text('{"status":"failed"}')
        live.mkdir(parents=True)
        (live / "supervisor.pid").write_text("1")
        transport = self.transport(app, volume_floor_bytes=2 ** 62)
        self.assertRefused("fly_exec.volume_below_floor", transport.launch,
                           self.host(), self.request("run-0003"))
        status = json.loads((remote / "housekeeping" / "status.json").read_text())
        self.assertEqual(status["removed"], ["run-0001"])
        self.assertEqual(status["exit_code"], 0, status)
        self.assertFalse((remote / "worktrees" / "run-0001").exists())
        self.assertNotIn("run-0001", git(self.repo, "worktree", "list"))
        # A fresh outcome stays for the core's poll; a live run keeps its worktree.
        self.assertTrue(settled.is_dir())
        self.assertTrue((remote / "worktrees" / "run-0002").is_dir())
        counts = dict(line.split(": ") for line in git(self.repo, "count-objects", "-v").splitlines())
        self.assertEqual((counts["packs"], counts["count"]), ("1", "0"), counts)
        # With room the placement proceeds and nothing is housekept.
        self.transport(app).launch(self.host(), self.request("run-0003"))
        self.assertTrue((remote / "runs" / "run-0003").is_dir())
        self.assertEqual(sum(fly_exec._HOUSEKEEPING_START_PROGRAM in call for call in app.execs()), 1)

    def test_placement_is_refused_below_the_volume_floor(self):
        """The repository, runs and worktrees share one filesystem (the
        volume under /data, or the root filesystem for an older row); a
        placement with less than the floor free would die with a full disk
        later, so it is refused before the launch program runs."""
        app = self.stub(machine("started"))
        transport = self.transport(app, volume_floor_bytes=2 ** 62)
        refused = self.assertRefused("fly_exec.volume_below_floor", transport.launch,
                                     self.host(), self.request())
        self.assertIn(str(self.repo), str(refused.failure.detail))
        self.assertFalse((self.repo / ".agentos-remote" / "runs").exists())
        upstream, base = self.upstream()
        self.assertRefused("fly_exec.volume_below_floor", self.checkout, transport, base,
                           bundle=fly_exec.repository_bundle(str(upstream), base))
        # The floor itself is one gibibyte of free space, measured on the Machine.
        self.assertEqual(fly_exec.VOLUME_FLOOR_BYTES, 1024 ** 3)
        self.transport(app).launch(self.host(), self.request())
        self.assertTrue((self.repo / ".agentos-remote" / "runs" / "run-0001").is_dir())

    def test_a_broken_bundle_is_refused(self):
        _upstream, base = self.upstream()
        app = self.stub(machine("started"))
        self.assertRefused("fly_exec.fetch_failed", self.checkout, self.transport(app), base,
                           bundle=b"not a git bundle")
        self.assertFalse((self.repo / ".agentos-remote" / "worktrees" / "run-0001").exists())

    def test_a_fetch_that_never_finishes_has_a_fixed_deadline(self):
        upstream, base = self.upstream()
        app = self.stub(machine("started"))

        def running(command, stdout):
            if command[2] == fly_exec._FETCH_WAIT_PROGRAM:
                self.elapsed += min(float(command[4]), 45)
                return json.dumps({"running": True})
            return stdout
        app.mutate = running
        self.assertRefused("fly_exec.fetch_timeout", self.checkout, self.transport(app), base,
                           bundle=fly_exec.repository_bundle(str(upstream), base))
        self.assertLessEqual(self.elapsed, fly_exec.FETCH_TIMEOUT_SECONDS + 0.1)

    def test_non_github_origin_and_missing_base_commit_are_refused(self):
        upstream, base = self.upstream()
        app = self.stub(machine("started"))
        self.assertRefused("fly_exec.repository_not_github", self.checkout,
                           self.transport(app), base, bundle=b"", origin="https://gitlab.com/o/r.git")
        self.assertRefused("fly_exec.base_commit_missing", fly_exec.repository_bundle,
                           str(upstream), "c" * 40)
        self.assertIsNone(fly_exec.core_repository_access())

    def test_large_input_needs_the_private_network(self):
        app = self.stub(machine("started"))
        transport = self.transport(app)
        with mock.patch.object(fly_exec, "PIECEWISE_PUSH_MAX_BYTES", 16):
            self.assertRefused("fly_exec.private_network_required", transport.push_bytes,
                               self.host(), "m1machine", b"x" * 17)

    def test_guarded_launch_transport_keeps_the_fly_checkout(self):
        from agentos.storage.service_launch import launch_transport
        routing = mock.Mock()
        guarded = mock.Mock()
        transport = launch_transport(routing, guarded)
        self.assertIs(transport.fly, routing.fly)
        self.assertIs(transport.run, routing.run)
        self.assertIs(transport.launch, guarded)
        self.assertIsNone(launch_transport(SimpleNamespace(run=routing.run), guarded).fly)

    def test_service_prep_keeps_the_ssh_lane_and_bundles_only_for_fly(self):
        ssh_host = RemoteHost("jamburgr", "brian@jamburgr", "/srv/a", ("codex",))
        routing = mock.Mock()
        service = SimpleNamespace(remote_transport=routing, graph=object())
        repository = {"base_branch": "main", "base_commit": "c" * 40, "root": "/core/repo"}
        facts = dict(origin=GITHUB_ORIGIN, repository=repository, branch="agentos/x",
                     worktree="/w", remote_state="/s")
        self.assertIs(fly_exec.prepare_remote_checkout(service, ssh_host, ["prep"], **facts), routing.run.return_value)
        routing.run.assert_called_once_with(ssh_host, ["prep"], timeout=120)
        with mock.patch.object(fly_exec, "repository_bundle", return_value=b"bundle") as bundle:
            self.assertIs(fly_exec.prepare_remote_checkout(service, self.host(), ["prep"], **facts),
                          routing.fly.prepare_checkout.return_value)
            # The transport builds the bundle once it knows what the worker holds.
            build = routing.fly.prepare_checkout.call_args.kwargs["bundle"]
            bundle.assert_not_called()
            self.assertEqual(build(["d" * 40]), b"bundle")
        bundle.assert_called_once_with("/core/repo", "c" * 40, host="fly-claude", exclude=["d" * 40])
        routing.run.assert_called_once()
        self.assertEqual(routing.fly.prepare_checkout.call_args.kwargs['required'], ())

    def test_service_reissue_fetches_pinned_composition_and_resets_fly_worktree(self):
        from agentos.gate_reissue import compose_reissue_start
        upstream, base = self.upstream()
        app = self.stub(machine("started"))
        transport = self.transport(app)
        # The worker already holds the base; only the pinned commit forces a transfer.
        self.checkout(transport, base, bundle=fly_exec.repository_bundle(str(upstream), base))
        git(upstream, "checkout", "-qb", "reviewed")
        (upstream / "reviewed.txt").write_text("reviewed code\n")
        git(upstream, "add", "reviewed.txt")
        git(upstream, "commit", "-qm", "reviewed")
        reviewed = git(upstream, "rev-parse", "HEAD")
        git(upstream, "checkout", "-q", "main")
        manager = WorktreeManager(repository_root=upstream, allocation_root=self.tmp / "allocations")
        composed = compose_reissue_start(manager, base=base, reviewed_head=reviewed)['prospective']
        routing = HostRoutingTransport(mock.Mock(), lambda: transport)
        remote = str(self.repo / ".agentos-remote")
        worktree = f"{remote}/worktrees/reissue"
        with mock.patch.object(transport, 'prepare_checkout', wraps=transport.prepare_checkout) as prepare, \
                mock.patch.object(fly_exec, 'repository_bundle', wraps=fly_exec.repository_bundle) as bundle:
            fly_exec.prepare_remote_checkout(SimpleNamespace(remote_transport=routing), self.host(), [],
                origin=GITHUB_ORIGIN, repository={'root': str(upstream), 'base_commit': base},
                branch='agentos/reissue', worktree=worktree, remote_state=remote, start_commit=composed)
        self.assertEqual(prepare.call_args.kwargs['required'], (composed,))
        bundle.assert_called_once_with(str(upstream), base, host=self.host().name, exclude=[base])
        self.assertEqual(git(self.repo, 'cat-file', '-t', composed), 'commit')
        self.assertEqual(git(worktree, 'rev-parse', 'HEAD'), composed)
        self.assertEqual((Path(worktree) / 'reviewed.txt').read_text(), 'reviewed code\n')
        commands = [carried(command)[0] for command in app.execs()]
        reset = next(command for command in commands if 'git reset --hard' in ' '.join(command))
        self.assertIn('git merge-base --is-ancestor', reset[2])
        self.assertLess(reset[2].index('merge-base'), reset[2].index('reset --hard'))
        self.assertEqual(reset[-3:], [worktree, base, composed])

    def test_service_reissue_checks_ancestry_and_missing_commit_on_both_lanes(self):
        upstream, _ = self.upstream()
        git(upstream, 'checkout', '-qb', 'unrelated')
        (upstream / 'README.md').write_text('sibling\n')
        git(upstream, 'commit', '-qam', 'sibling')
        sibling = git(upstream, 'rev-parse', 'HEAD')
        git(upstream, 'checkout', '-q', 'main')
        (upstream / 'README.md').write_text('advanced base\n')
        git(upstream, 'commit', '-qam', 'base advanced')
        base = git(upstream, 'rev-parse', 'HEAD')
        git(upstream, 'checkout', '-qb', 'composed')
        (upstream / 'README.md').write_text('reviewed\n')
        git(upstream, 'commit', '-qam', 'composed')
        composed = git(upstream, 'rev-parse', 'HEAD')
        app = self.stub(machine('started'))
        transport = self.transport(app)
        self.checkout(transport, base, bundle=fly_exec.repository_bundle(str(upstream), base))
        ssh_host = RemoteHost('ssh', 'user@worker', str(self.repo), ('codex',))

        def ssh_run(host, argv, *, timeout, **kwargs):
            result = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
            if result.returncode:
                raise RemoteError(TransportFailure.process_exit(code='remote.command_failed', host=host.name,
                    leg='transfer', exit_code=result.returncode, stderr=result.stderr))
            return {'exit_code': 0, 'stdout': result.stdout, 'stderr': result.stderr}

        ssh = mock.Mock(run=mock.Mock(side_effect=ssh_run))
        routing = HostRoutingTransport(ssh, lambda: transport)
        remote = str(self.repo / '.agentos-remote')
        for host in (self.host(), ssh_host):
            for case, start in (('valid', composed), ('missing', 'f' * 40), ('sibling', sibling)):
                with self.subTest(lane=host.kind, case=case):
                    branch = f'agentos/{host.kind}-{case}'
                    worktree = f'{remote}/worktrees/{host.kind}-{case}'
                    prep = ['git', '-C', str(self.repo), 'worktree', 'add', '-b', branch, worktree, base]
                    facts = dict(origin=GITHUB_ORIGIN, repository={'root': str(upstream), 'base_commit': base},
                                 branch=branch, worktree=worktree, remote_state=remote, start_commit=start)
                    if case == 'valid':
                        fly_exec.prepare_remote_checkout(SimpleNamespace(remote_transport=routing), host, prep, **facts)
                        self.assertEqual(git(worktree, 'rev-parse', 'HEAD'), composed)
                    else:
                        with self.assertRaisesRegex(WorktreeError, 'gate_reissue.textual_conflicts'):
                            fly_exec.prepare_remote_checkout(SimpleNamespace(remote_transport=routing), host, prep, **facts)
                        self.assertEqual(git(worktree, 'rev-parse', 'HEAD'), base, 'failed ancestry never resets')


class DiagnoseTest(FlyExecCase):
    """Doctor reports fly hosts through the Machines API, never over SSH."""

    def test_disabled_host_still_reports_its_machine_without_starting_it(self):
        app = self.stub(machine("stopped"))
        self.policy[fly_exec.ENABLED_KEY] = False
        report = self.transport(app).diagnose(self.host())
        self.assertEqual((report["status"], report["error"], report["machine_state"]),
                         ("disabled", "fly_exec.disabled", "stopped"))
        self.assertEqual(report["engines"], [{"engine": "claude", "status": "not_run",
                                              "reason": "machine_stopped"}])
        self.assertEqual(app.machines["m1machine"]["state"], "stopped")
        self.assertEqual(app.execs(), [])

    def test_started_host_reports_the_engine_canary(self):
        app = self.stub(machine("started"))
        self.worker_image()
        report = self.transport(app).diagnose(self.host())
        self.assertEqual((report["status"], report["machine_id"]), ("healthy", "m1machine"))
        self.assertEqual(report["engines"][0]["status"], "healthy")
        self.assertEqual(report["machine_minutes_ceiling"], 120)

    def test_doctor_routes_fly_hosts_away_from_ssh(self):
        from agentos.runner.remote import SSHTransport
        app = self.stub(machine("stopped"))
        ssh = mock.Mock(spec=SSHTransport)
        (self.state / "hosts.json").write_text(json.dumps({"hosts": [fly_entry(self.repo)]}))
        routing = HostRoutingTransport(ssh, lambda: self.transport(app))
        report = diagnose_hosts(self.state, routing)
        self.assertEqual(report["hosts"][0]["kind"], "fly")
        self.assertEqual(report["hosts"][0]["status"], "healthy")
        self.assertEqual(ssh.mock_calls, [])
        bare = diagnose_hosts(self.state, ssh)
        self.assertEqual((bare["hosts"][0]["status"], bare["hosts"][0]["error"]),
                         ("not_probed", "fly_exec.transport_unavailable"))
        self.assertEqual(ssh.mock_calls, [])

    def test_unreachable_api_is_a_typed_report(self):
        app = self.stub(machine("stopped"))
        app.fail_next = (500, '{"error":"boom"}')
        report = self.transport(app).diagnose(self.host())
        self.assertEqual((report["status"], report["error"]), ("unreachable", "fly_exec.api_failed"))


class CostCeilingCardTest(NativeFlyExecCase):
    """One owner card per UTC day at the daily Machine-minutes ceiling."""

    def setUp(self):
        super().setUp()
        from agentos.system_health import OPERATOR_ATTENTION, cards
        self.service = self.make_service()
        self.service.notifier = mock.Mock()
        self.app = self.stub(machine("started"))
        self.service.remote_transport = HostRoutingTransport(
            mock.Mock(), lambda: self.transport(self.app))
        (self.state / "hosts.json").write_text(json.dumps({"hosts": [fly_entry(self.repo)]}))
        self.cards = lambda: [card for card in cards(self.graph, OPERATOR_ATTENTION)
                              if card.payload["source"] == "fly-exec"]
        self.now = 1_800_000_000.0 - 1_800_000_000.0 % 86400 + 3600  # 01:00 UTC

    def use(self, minutes):
        ledger = self.service.remote_transport.fly.ledger
        ledger.opened(APP, "m1machine")
        self.now += minutes * 60

    def test_below_the_ceiling_raises_nothing(self):
        self.use(30)
        self.assertIsNone(fly_exec.fly_housekeeping(self.service)["cost_ceiling"])
        self.assertEqual(self.cards(), [])

    def test_one_card_per_day_at_the_ceiling(self):
        self.use(121)
        first = fly_exec.cost_ceiling_card(self.service, load_hosts(self.state))
        again = fly_exec.fly_housekeeping(self.service)["cost_ceiling"]
        self.assertEqual(first["decision"], again["decision"])
        (card,) = self.cards()
        day = time.strftime("%Y-%m-%d", time.gmtime(self.now))
        self.assertEqual(card.payload["episode"], f"fly_exec.cost_ceiling.{day}")
        self.assertIn("121 of 120 Fly Machine-minutes", card.payload["why_now"])
        self.now += 86400
        self.use(121)
        fly_exec.fly_housekeeping(self.service)
        self.assertEqual(len(self.cards()), 2)

    def test_unreadable_ledger_pages_and_no_fly_host_stays_quiet(self):
        (self.state / fly_exec.USAGE_FILENAME).write_text("not json")
        result = fly_exec.fly_housekeeping(self.service)["cost_ceiling"]
        self.assertEqual(result["status"], "paged")
        self.assertIn("unreadable", self.cards()[0].payload["why_now"])
        self.assertIsNone(fly_exec.cost_ceiling_card(self.service, ()))

    def test_housekeeping_returns_the_check_cell_sweep_and_survives_its_failure(self):
        self.use(121)
        with mock.patch("agentos.runner.fly_verify.sweep_orphan_cells", side_effect=RuntimeError("boom")):
            failed = fly_exec.fly_housekeeping(self.service)
        self.assertEqual(failed["check_cells"]["status"], "error")
        self.assertIn("boom", failed["check_cells"]["reason"])
        self.assertEqual(failed["stopped"], [{"host": "fly-claude", "machine_id": "m1machine", "action": "stopped"}])
        self.assertEqual(failed["cost_ceiling"]["status"], "paged")
        swept = {"status": "ok", "stopped": [{"machine_id": "m-old"}], "kept": []}
        with mock.patch("agentos.runner.fly_verify.sweep_orphan_cells", return_value=swept) as sweep:
            result = fly_exec.fly_housekeeping(self.service)
        sweep.assert_called_once_with(self.service)
        self.assertEqual(result["check_cells"], swept)
        self.assertEqual(result["cost_ceiling"]["decision"], failed["cost_ceiling"]["decision"])
        self.assertEqual(len(self.cards()), 1)


class RoutingTest(unittest.TestCase):
    def test_ssh_hosts_keep_the_ssh_lane(self):
        ssh = mock.Mock()
        ssh.probe.return_value = {"reachable": True}
        built = []
        routing = HostRoutingTransport(ssh, lambda: built.append(1))
        host = RemoteHost("jamburgr", "brian@jamburgr", "/srv/a", ("codex",))
        self.assertEqual(routing.probe(host), {"reachable": True})
        self.assertIsNone(routing.read_candidate_bundle(host, "/srv/a", "agentos/x", "a" * 40, "b" * 40))
        self.assertEqual(routing.stop_idle([host]), [])
        self.assertEqual(built, [])

    def test_service_default_transport_routes_by_kind(self):
        routing = fly_exec.default_remote_transport(Path(tempfile.gettempdir()))
        self.assertIsInstance(routing, HostRoutingTransport)
        self.assertEqual(type(routing.ssh).__name__, "SSHTransport")


class TurnMachines:
    """Fully in-memory worker for Oracle routing and elapsed-time tests."""

    def __init__(self, transcript="", *, complete=True):
        self.transcript, self.complete = transcript, complete
        self.elapsed, self.calls, self.request = 0.0, [], None
        self.starting, self.block_exec, self.polls = False, False, 0
        self.staged_request, self.files = bytearray(), {}
        self.launches, self.missing_once, self.status = 0, False, {"exit_code": 0}

    def advance(self, seconds):
        self.elapsed += seconds

    def http(self, method, url, body, headers, *, timeout):
        from agentos.oracle import remote_turn
        payload = json.loads(body) if body else None
        self.calls.append((method, url, payload, timeout))
        if self.block_exec and url.endswith("/exec"):
            self.advance(timeout)
            raise TimeoutError("injected blocking operation expired")
        self.advance(min(0.01, timeout))
        if url.endswith("/machines"):
            return 200, json.dumps([machine("starting" if self.starting else "started")])
        if not url.endswith("/exec"):
            return 200, json.dumps(machine("starting" if self.starting else "started"))
        if fly_refusal(payload):
            return 200, PAYLOAD_TOO_LARGE
        command, stdin = carried(payload["command"], self.files.pop)
        program = command[2] if len(command) > 2 else ""
        result = ""
        if program == fly_exec._STAGE_PROGRAM:
            result = command[3] if len(command) > 3 else f"/tmp/agentos-stage-{len(self.files)}"
            self.files[result] = bytearray()
        elif program == fly_exec._APPEND_PROGRAM:
            self.files[command[3]].extend(base64.b64decode(command[4]))
        elif program == fly_exec._CHECK_PROGRAM:
            data = self.files[command[3]]
            assert (len(data), hashlib.sha256(data).hexdigest()) == (int(command[5]), command[4])
        elif program == remote_turn._LAUNCH:
            control = json.loads(stdin)
            self.staged_request = self.files[command[3] + "/request.bytes"]
            assert hashlib.sha256(self.staged_request).hexdigest() == control["sha256"]
            self.request = json.loads(self.staged_request)
            self.request["seconds"] = control["seconds"]
            self.launches += 1
        elif program == remote_turn._POLL:
            self.polls += 1
            transcript = self.transcript(self.request) if callable(self.transcript) else self.transcript
            offset = int(command[-1])
            missing, self.missing_once = self.missing_once, False
            result = json.dumps({"stdout": transcript[offset:], "transcript": transcript,
                                 "stderr": "", "status": self.status if self.complete else None,
                                 "missing": missing})
        return 200, json.dumps({"exit_code": 0, "stdout": result, "stderr": ""})

    def transport(self, root, **options):
        return FlyExecTransport(state_root=root, token=TOKEN, http=self.http, private_address="",
            policy=lambda key: True if key == fly_exec.ENABLED_KEY else 120,
            repository_access=lambda: None, engine_canary=None,
            monotonic=lambda: self.elapsed, sleep=self.advance, **options)


class OracleSessionSaveTest(NativeFlyExecCase):
    def test_schema_failure_saves_the_session_before_repair_resumes_on_its_host(self):
        from agentos.oracle.planner import Planner
        from agentos.oracle import remote_turn
        from tests.test_oracle_transport_schema_conformance import TRANSPORTS

        for engine, thread_id in (("claude", "sess-1"), ("codex", "thread-1")):
            with self.subTest(engine=engine):
                state = self.state / engine
                make_delegate, stream = TRANSPORTS[engine]
                requests = []
                key = remote_turn.session_key(engine, thread_id)
                host = self.host(engines=[engine], engine_slots={engine: 1})

                def transcript(request):
                    requests.append(request)
                    if len(requests) == 1:
                        return stream("not a JSON reply")
                    record = json.loads((state / remote_turn.SESSION_HOSTS / f"{key}.json").read_text())
                    self.assertEqual(record["host"], host.name)
                    self.assertEqual(request["session_key"], key)
                    self.assertIn(thread_id, request["argv"])
                    return stream(json.dumps({"kind": "message", "text": "Repaired.", "mission": None}))

                worker = TurnMachines(transcript)
                transport = remote_turn.FlyOracleTransport(
                    make_delegate(state), host, state_root=state, fly=worker.transport(state))
                with mock.patch.object(transport, "_snapshot", return_value=b"snapshot"), \
                        mock.patch.object(transport, "_call", wraps=transport._call) as call:
                    planner = Planner(self.graph, {engine: transport}, {engine})
                    turn = planner._turn(transport, prompt="Reply to the owner.",
                                         thread_id=thread_id, workdir=self.repo)
                self.assertEqual(json.loads(turn.message)["text"], "Repaired.")
                self.assertEqual(worker.launches, 2)
                self.assertIn("JSON", requests[1]["prompt"])
                operations = [args for args, _kwargs in call.call_args_list
                              if args[1] in (remote_turn._SAVE_SESSION, remote_turn._REMOVE,
                                             remote_turn._LAUNCH)]
                self.assertEqual([args[1] for args in operations], [
                    remote_turn._LAUNCH, remote_turn._SAVE_SESSION, remote_turn._REMOVE,
                    remote_turn._LAUNCH, remote_turn._SAVE_SESSION, remote_turn._REMOVE])
                self.assertEqual(operations[1][2], operations[2][2])
                self.assertEqual(operations[1][3], key)
                self.assertEqual({args[0] for args in operations}, {"m1machine"})


class TurnAdoptionTest(FlyExecCase):
    """A core restart re-attaches to the planning turn still on its worker (hot-restart plan, step 1)."""

    def test_real_snapshot_key_is_clock_independent_and_content_bound(self):
        from agentos.oracle import remote_turn
        git(self.repo, "init", "-q")
        source = self.repo / "source.py"
        source.write_text("value = 1\n")
        git(self.repo, "add", "source.py")
        transport = self.remote(TurnMachines())
        request = {"engine": "codex", "argv": ["codex"], "prompt": "plan",
                   "files": {}, "session_key": None}
        snapshots = []
        for stamp in (NOW, NOW + 60):
            with mock.patch.object(time, "time", return_value=stamp):
                snapshots.append(transport._snapshot(self.repo))
        self.assertEqual(snapshots[0], snapshots[1])
        self.assertEqual(remote_turn.turn_key(request, snapshots[0]),
                         remote_turn.turn_key(request, snapshots[1]))
        metadata = source.stat()
        source.write_text("value = 2\n")
        os.utime(source, ns=(metadata.st_atime_ns, metadata.st_mtime_ns))
        with mock.patch.object(time, "time", return_value=NOW):
            changed = transport._snapshot(self.repo)
        self.assertNotEqual(remote_turn.turn_key(request, snapshots[0]),
                            remote_turn.turn_key(request, changed))

    def test_real_snapshot_is_adopted_after_restart_at_a_different_time(self):
        from tests.test_oracle_transport_schema_conformance import _codex_stream
        git(self.repo, "init", "-q")
        (self.repo / "source.py").write_text("value = 1\n")
        git(self.repo, "add", "source.py")
        app = TurnMachines(_codex_stream("original turn"), complete=False)
        with mock.patch.object(time, "time", return_value=NOW):
            self.interrupted_turn(app)
        app.complete = True
        process, boot = self.restarted()
        with process, boot, mock.patch.object(time, "time", return_value=NOW + 60):
            turn = self.remote(app).run_turn(prompt="plan the widget", workdir=self.repo, timeout_seconds=30)
        self.assertEqual(app.launches, 1)
        self.assertIn("original turn", turn.message)

    def remote(self, app):
        from agentos.oracle.transport import select_cli_transport
        host = self.host(engines=["codex"], engine_slots={"codex": 1})
        return select_cli_transport("codex", hosts=[host], state_root_path=self.state,
                                    fly=app.transport(self.state))

    def interrupted_turn(self, app):
        """The first core process launches the turn and dies before collecting it."""
        from agentos.oracle.remote_turn import FlyOracleTransport
        from agentos.oracle.transport import OracleError
        with mock.patch.object(FlyOracleTransport, "_drop_record"), self.assertRaises(OracleError):
            self.remote(app).run_turn(prompt="plan the widget", workdir=self.repo, timeout_seconds=2)
        self.assertEqual(app.launches, 1)
        self.assertEqual(len(list((self.state / "oracle-turns").glob("*.json"))), 1)

    def restarted(self):
        from agentos.oracle import remote_turn
        return [mock.patch.object(remote_turn, "PROCESS_ID", "restarted-core"),
                mock.patch.object(remote_turn, "_kernel_boot", return_value="new-boot")]

    def run_after_restart(self, app, prompt="plan the widget"):
        from agentos.oracle.remote_turn import FlyOracleTransport
        patches = self.restarted()
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        with mock.patch.object(FlyOracleTransport, "_snapshot", return_value=b"snapshot"):
            return self.remote(app).run_turn(prompt=prompt, workdir=self.repo, timeout_seconds=30)

    def test_a_restarted_core_collects_the_running_turn_instead_of_launching(self):
        from agentos.oracle.remote_turn import FlyOracleTransport
        from tests.test_oracle_transport_schema_conformance import _codex_stream
        app = TurnMachines(_codex_stream("plan from the first launch"), complete=False)
        with mock.patch.object(FlyOracleTransport, "_snapshot", return_value=b"snapshot"):
            self.interrupted_turn(app)
        app.complete = True  # the turn finished on the worker while the core restarted
        turn = self.run_after_restart(app)
        self.assertEqual(app.launches, 1, "no second 10-15 minute turn")
        self.assertIn("plan from the first launch", turn.message)
        self.assertEqual(list((self.state / "oracle-turns").glob("*.json")), [], "record dropped once collected")

    def test_a_vanished_turn_or_a_different_request_launches_anew(self):
        from agentos.oracle.remote_turn import FlyOracleTransport
        from tests.test_oracle_transport_schema_conformance import _codex_stream
        for case in ("vanished", "different_request"):
            with self.subTest(case=case):
                app = TurnMachines(_codex_stream("fresh plan"), complete=False)
                with mock.patch.object(FlyOracleTransport, "_snapshot", return_value=b"snapshot"):
                    self.interrupted_turn(app)
                app.complete = True
                app.missing_once = case == "vanished"
                self.run_after_restart(app, prompt="plan the widget" if case == "vanished" else "another plan")
                self.assertEqual(app.launches, 2)
                for record in (self.state / "oracle-turns").glob("*.json"):
                    record.unlink()

    def test_a_live_owner_keeps_its_turn(self):
        from agentos.oracle.remote_turn import FlyOracleTransport
        from tests.test_oracle_transport_schema_conformance import _codex_stream
        app = TurnMachines(_codex_stream("plan"), complete=False)
        with mock.patch.object(FlyOracleTransport, "_snapshot", return_value=b"snapshot"):
            self.interrupted_turn(app)
            app.complete = True
            # Same process, same boot: the recording process may still be polling it.
            self.remote(app).run_turn(prompt="plan the widget", workdir=self.repo, timeout_seconds=30)
        self.assertEqual(app.launches, 2)


class WorkerFailureTest(FlyExecCase):
    """A failed worker turn names its real exception, without worker paths."""

    def failed_turn(self, error):
        from agentos.oracle import remote_turn
        from agentos.runner import linux_sandbox
        root = Path(tempfile.mkdtemp(prefix="agentos-oracle-", dir=self.tmp))
        (root / "request.json").write_text(json.dumps({"engine": "codex", "argv": ["codex"],
            "prompt": "plan", "files": {}, "seconds": 30, "session_key": None}))
        with tarfile.open(root / "snapshot.tar.gz", "w:gz"):
            pass
        failure = error(root) if callable(error) else error
        with mock.patch.object(linux_sandbox, "run_oracle_readonly", side_effect=failure), \
                mock.patch.object(signal, "signal"):
            remote_turn.worker_turn(str(root))
        return root, json.loads((root / "status.json").read_text())

    def test_worker_records_the_exception_class_and_a_redacted_bounded_detail(self):
        from agentos.oracle import remote_turn
        root, status = self.failed_turn(lambda root: RuntimeError(f"boom {root}"))
        self.assertEqual(status, {"error": "containment or worker unavailable",
                                  "exception": "RuntimeError", "detail": "boom <turn>"})
        self.assertNotIn(str(root), json.dumps(status))
        sessions = remote_turn.SESSION_ROOT
        _, status = self.failed_turn(lambda root: OSError(
            f"{sessions}/key and {root}/runtime " + "x" * 400))
        self.assertEqual(status["exception"], "OSError")
        self.assertTrue(status["detail"].startswith("<session>/key and <turn>/runtime x"))
        self.assertEqual(len(status["detail"]), 300)
        self.assertNotIn(sessions, status["detail"])

    def test_worker_timeouts_still_record_timeout_alone(self):
        for error in (TimeoutError(), subprocess.TimeoutExpired(["codex"], 1)):
            with self.subTest(error=type(error).__name__):
                self.assertEqual(self.failed_turn(error)[1], {"error": "timeout"})

    def test_core_reports_the_worker_exception_and_degrades_for_older_workers(self):
        from agentos.oracle.transport import select_cli_transport, OracleError
        from agentos.oracle.remote_turn import FlyOracleTransport
        cases = [({"error": "containment or worker unavailable", "exception": "RuntimeError",
                   "detail": "boom <turn>"}, "containment or worker unavailable: RuntimeError: boom <turn>"),
                 ({"error": "containment or worker unavailable"}, "containment or worker unavailable")]
        for status, detail in cases:
            with self.subTest(detail=detail):
                app = TurnMachines("")
                app.status = status
                transport = select_cli_transport("claude", hosts=[self.host()],
                    state_root_path=self.state, fly=app.transport(self.state))
                with mock.patch.object(FlyOracleTransport, "_snapshot", return_value=b"snapshot"), \
                        self.assertRaises(OracleError) as caught:
                    transport.run_turn(prompt="inspect", workdir=self.repo, timeout_seconds=30)
                self.assertEqual(caught.exception.code, "oracle.transport_unavailable")
                self.assertEqual(caught.exception.detail, detail)


class DeadlineTest(FlyExecCase):
    def test_machine_start_timeout_includes_blocking_calls_and_preserves_poll_cap(self):
        app = TurnMachines(); app.starting = True
        transport = app.transport(self.state, start_timeout=2, poll_seconds=0.5, state_polls=100)
        self.assertRefused("fly_exec.start_timeout", transport.ensure_started, self.host())
        self.assertAlmostEqual(app.elapsed, 2)
        self.assertTrue(all(call[-1] <= 2 for call in app.calls))
        capped = TurnMachines(); capped.starting = True
        self.assertRefused("fly_exec.start_timeout", capped.transport(self.state, state_polls=2).ensure_started, self.host())
        self.assertLess(capped.elapsed, 60)

    def test_exec_timeout_bounds_the_http_call(self):
        app = TurnMachines(); app.block_exec = True
        self.assertRefused("fly_exec.exec_timeout", app.transport(self.state).run,
                           self.host(), ["true"], timeout=2)
        self.assertAlmostEqual(app.elapsed, 2)
        self.assertLessEqual(app.calls[-1][-1], 2)

    def test_success_before_deadline(self):
        app = TurnMachines()
        result = app.transport(self.state).run(self.host(), ["true"], timeout=2)
        self.assertEqual(result["exit_code"], 0)
        self.assertLess(app.elapsed, 2)

    def test_missing_status_json_and_active_log_without_completion_share_turn_deadline(self):
        from agentos.oracle.transport import select_cli_transport, OracleError
        from agentos.oracle.remote_turn import FlyOracleTransport
        for transcript in ("", "active log\n"):
            with self.subTest(transcript=transcript):
                app = TurnMachines(transcript, complete=False)
                transport = select_cli_transport("claude", hosts=[self.host()],
                    state_root_path=self.state, fly=app.transport(self.state))
                with mock.patch.object(FlyOracleTransport, "_snapshot", return_value=b"snapshot"), self.assertRaises(OracleError) as caught:
                    transport.run_turn(prompt="inspect", workdir=self.repo, timeout_seconds=2)
                self.assertEqual(caught.exception.code, "oracle.turn_timeout")
                self.assertAlmostEqual(app.elapsed, 2)
                polls = app.polls
                self.assertGreater(polls, 0)
                self.assertLess(polls, 12)
                self.assertTrue(all(call[-1] <= 2 for call in app.calls))

    def test_planning_snapshot_skips_binary_files(self):
        import io as io_module
        import tarfile as tar_module
        from agentos.oracle.remote_turn import FlyOracleTransport
        repository = self.tmp / "binary-snapshot"
        repository.mkdir()
        subprocess.run(["git", "init", "-q", str(repository)], check=True)
        (repository / "notes.md").write_text("plain text\n")
        (repository / "diagram.png").write_bytes(b"\x89PNG\r\n" + b"x" * 64)
        (repository / "blob.dat").write_bytes(b"abc\0def")
        subprocess.run(["git", "-C", str(repository), "add", "-A"], check=True)
        transport = FlyOracleTransport.__new__(FlyOracleTransport)
        transport.fly = SimpleNamespace(remaining=lambda *args: 60)
        with tar_module.open(fileobj=io_module.BytesIO(transport._snapshot(repository)), mode="r:gz") as archive:
            self.assertEqual(sorted(archive.getnames()), ["notes.md"])

    def test_read_only_snapshot_and_private_login_argv(self):
        from agentos.runner import linux_sandbox as ls
        repository = self.tmp / "snapshot"
        runtime = self.tmp / "runtime"
        command = ls.oracle_argv(["/usr/local/bin/claude", "-p"], repository=repository,
            runtime=runtime, identity=ls.EgressIdentity(1001, 1001))
        self.assertIn(ls.BWRAP, command)
        last_ro = next(index for index, value in enumerate(command)
                       if value == "--ro-bind-try" and command[index + 1] == str(repository))
        self.assertEqual(command[last_ro + 1:last_ro + 3], [str(repository)] * 2)
        self.assertIn(str(runtime / "inputs"), command)
        self.assertIn(str(runtime / "home"), command)
        self.assertNotIn(TOKEN, " ".join(command))

    def test_missing_worker_containment_refuses_before_engine_launch(self):
        from agentos.runner import linux_sandbox as ls
        with mock.patch.object(ls.pwd, "getpwnam", return_value=SimpleNamespace(
                pw_uid=1001, pw_gid=1001, pw_dir=ls.WORKER_HOME)), \
                mock.patch.object(ls, "probe", return_value=(False, "bubblewrap absent")), \
                mock.patch.object(ls.subprocess, "run") as launch:
            with self.assertRaises(ls.LinuxSandboxError):
                ls.run_oracle_readonly({"engine": "claude", "argv": ["/usr/local/bin/claude"]},
                    repository=self.repo, runtime=self.tmp)
            launch.assert_not_called()


    def test_worker_login_is_isolated_scrubbed_and_provider_egress_is_required(self):
        from contextlib import ExitStack, nullcontext
        from agentos.runner import linux_sandbox as ls, egress
        from agentos.runner.engine_credentials import WORKER_CREDENTIAL_DIR
        from agentos.oracle import remote_turn
        worker_home = self.tmp / "login"
        credentials = worker_home / WORKER_CREDENTIAL_DIR
        credentials.mkdir(parents=True)
        secret = "arbitrary-worker-subscription-secret"
        (credentials / "claude-oauth-token").write_text(secret)
        (credentials / "claude-oauth-token").chmod(0o600)
        self.assertEqual(ls._oracle_login(credentials / "claude-oauth-token", os.getuid()), secret)
        stored = "stored-provider-session-token-0123456789"
        (worker_home / "settings.json").write_text(json.dumps({"cacheKey": "v1", "sessionToken": stored}))
        reply = "GET /api/agent/v1/x after a fresh server authorization check. " + stored
        replies = []
        sessions = self.tmp / "session-cache"
        key = remote_turn.session_key("claude", "resume-1")
        cached = sessions / key; cached.mkdir(parents=True)
        (cached / "session.json").write_text('{"session_id":"resume-1"}')
        runtime = self.tmp / "private-runtime"; runtime.mkdir()
        (runtime / "inputs").mkdir()
        request = {"engine": "claude", "argv": ["/usr/local/bin/claude", "-p"],
                   "prompt": "inspect", "seconds": 3, "repository_path": str(self.repo), "session_key": key}
        for contained in (True, False):
            target = runtime / str(contained); target.mkdir()
            (target / "inputs").mkdir()
            with self.subTest(contained=contained), ExitStack() as stack:
                stack.enter_context(mock.patch.object(ls, "WORKER_HOME", str(worker_home)))
                stack.enter_context(mock.patch.object(remote_turn, "SESSION_ROOT", str(sessions)))
                stack.enter_context(mock.patch.object(ls, "_oracle_login", return_value=secret))
                stack.enter_context(mock.patch.object(ls.pwd, "getpwnam", return_value=SimpleNamespace(
                    pw_uid=1001, pw_gid=1001, pw_dir=str(worker_home))))
                stack.enter_context(mock.patch.object(ls, "probe", return_value=(True, "")))
                stack.enter_context(mock.patch.object(ls.os, "access", return_value=True))
                stack.enter_context(mock.patch.object(ls, "_chown_tree"))
                stack.enter_context(mock.patch.object(ls, "_run_lock", return_value=nullcontext()))
                install = stack.enter_context(mock.patch.object(ls, "install_egress_rules",
                    **({"return_value": "proved"} if contained else {
                        "side_effect": ls.LinuxSandboxError("egress.linux_unavailable")})))
                removed = stack.enter_context(mock.patch.object(ls, "remove_egress_rules"))
                stack.enter_context(mock.patch.object(egress, "run_cell", return_value=nullcontext(
                    {"HTTPS_PROXY": "http://worker-proxy.invalid"})))
                def process(argv, **kwargs):
                    self.assertEqual(kwargs["env"]["CLAUDE_CODE_OAUTH_TOKEN"], secret)
                    self.assertNotIn("ANTHROPIC_API_KEY", kwargs["env"])
                    self.assertNotIn(secret, " ".join(argv))
                    self.assertEqual(kwargs["seconds"], 3)
                    replies.append(kwargs["scrub"](reply, prose=True))
                    return kwargs["scrub"](secret + " reply"), 0, kwargs["scrub"](secret)
                launch = stack.enter_context(mock.patch.object(ls, "_oracle_process", side_effect=process))
                stack.enter_context(mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": "core-api-key"}))
                if contained:
                    stdout, code, stderr = ls.run_oracle_readonly(request, repository=self.repo, runtime=target, session_root=sessions)
                    self.assertEqual((stdout, code, stderr), ("<redacted> reply", 0, "<redacted>"))
                    manifest = json.loads((target / egress.MANIFEST_NAME).read_text())
                    self.assertEqual(set(manifest["allowlist"]),
                        {"api.anthropic.com:443", "platform.claude.com:443", "claude.ai:443"})
                    self.assertTrue((target / "home" / WORKER_CREDENTIAL_DIR / "claude-oauth-token").exists())
                    self.assertEqual((credentials / "claude-oauth-token").read_text(), secret)
                    self.assertEqual((target / "home" / "session.json").read_text(), '{"session_id":"resume-1"}')
                    # The cache carries provider state only, with no job request or status.
                    staged = self.tmp / "completed" / "runtime"; staged.mkdir(parents=True)
                    import shutil
                    shutil.copytree(target / "home", staged / "home")
                    remote_turn._save_session(staged.parent, key)
                    self.assertFalse((sessions / key / "request.json").exists())
                    removed.assert_called_once()
                else:
                    with self.assertRaises(ls.LinuxSandboxError):
                        ls.run_oracle_readonly(request, repository=self.repo, runtime=target, session_root=sessions)
                    launch.assert_not_called()
                install.assert_called_once()
        # A model's reply keeps its words; only the stored credential goes.
        self.assertEqual(replies, [
            "GET /api/agent/v1/x after a fresh server authorization check. <redacted>"])

    def test_planner_reply_keeps_prose_and_stderr_keeps_the_full_scrub(self):
        from agentos.runner import linux_sandbox as ls
        from agentos.runner.remote import redact_secret_material
        prompt = "authorization check. token=abc123 Bearer abcdefghij sk-abcdefgh1234\n"
        seen = []
        stdout, code, stderr = ls._oracle_process(
            ["/bin/sh", "-c", "tee /dev/stderr"], cwd=str(self.tmp), env={}, prompt=prompt, seconds=10,
            scrub=redact_secret_material, on_output=seen.append)
        self.assertEqual(code, 0)
        self.assertEqual(stdout, "authorization check. token=<redacted> Bearer <redacted> <redacted>\n")
        self.assertEqual(seen[-1], stdout)
        self.assertEqual(stderr, "authorization <redacted> token=<redacted> Bearer <redacted> <redacted>\n")


class WholeModuleTest(unittest.TestCase):
    def test_all_behavioral_cases_complete_in_isolated_child(self):
        if os.environ.get("AGENTOS_FLY_EXEC_TEST_CHILD") == "1":
            return  # Only this recursive spawn is suppressed in the child.
        with tempfile.TemporaryDirectory(prefix="fly-module-child-") as directory:
            environment = dict(os.environ, AGENTOS_FLY_EXEC_TEST_CHILD="1",
                               AGENTOS_STATE_ROOT=directory, TMPDIR=directory)
            try:
                child = subprocess.run([sys.executable, "-m", "unittest", "tests.test_fly_exec", "-v"],
                    env=environment, capture_output=True, text=True, timeout=60,
                    cwd=Path(__file__).resolve().parents[1], check=False)
                self.assertEqual(child.returncode, 0, child.stdout + child.stderr)
            finally:
                # Helpers are only ours, under this child's disposable root.
                for path in Path(directory).rglob("supervisor.pid"):
                    try:
                        os.kill(int(path.read_text()), signal.SIGKILL)
                    except (OSError, ValueError):
                        pass


if __name__ == "__main__":
    unittest.main()


class HostLeaseTest(FlyExecCase):
    """One sandboxed identity per Machine: the core-side lease that keeps a
    second Oracle turn or run off a busy host."""

    def test_second_holder_waits_then_gives_up_and_release_frees_it(self):
        from agentos.runner.host_lease import HostLease
        first = HostLease(self.state, "fly-claude", monotonic=lambda: self.elapsed, sleep=self.advance)
        self.assertFalse(HostLease.held(self.state, "fly-claude"))
        self.assertTrue(first.acquire(0.0))
        self.assertTrue(HostLease.held(self.state, "fly-claude"))
        second = HostLease(self.state, "fly-claude", monotonic=lambda: self.elapsed, sleep=self.advance)
        started = self.elapsed
        self.assertFalse(second.acquire(3.0, poll_seconds=1.0))
        self.assertGreaterEqual(self.elapsed - started, 3.0)
        self.assertFalse(HostLease.held(self.state, "fly-codex"))
        first.release()
        self.assertFalse(HostLease.held(self.state, "fly-claude"))
        self.assertTrue(second.acquire(0.0))
        second.release()

    def test_launch_holds_the_host_until_the_run_settles(self):
        from agentos.runner.host_lease import HostLease
        app = self.stub(machine("started"))
        transport = self.transport(app)
        host = self.host()
        location = transport.launch(host, self.request())
        self.assertTrue(HostLease.held(self.state, host.name))
        self.assertEqual(transport.poll(host, location)["status"], "running")
        self.assertTrue(HostLease.held(self.state, host.name))
        (Path(location["run_dir"]) / "finish").write_text("")
        self.wait_status(transport, host, location, "succeeded")
        self.assertFalse(HostLease.held(self.state, host.name))

    def test_launching_process_lets_the_host_go_after_another_process_settles_the_run(self):
        # The Brain process launches; the worker polls the run to its end.
        # The lease lives in the launcher, which must reconcile it itself.
        from agentos.runner.host_lease import HostLease
        app = self.stub(machine("started"))
        launcher, poller = self.transport(app), self.transport(app)
        host = self.host()
        location = launcher.launch(host, self.request())
        (Path(location["run_dir"]) / "finish").write_text("")
        self.wait_status(poller, host, location, "succeeded")
        self.assertTrue(HostLease.held(self.state, host.name))
        poller.reconcile_run_leases([host])
        self.assertTrue(HostLease.held(self.state, host.name))
        routing = HostRoutingTransport(ssh=None, fly_factory=lambda: launcher)
        routing.reconcile_run_leases([host])
        self.assertTrue(HostLease.held(self.state, host.name), "no Fly lane built yet")
        self.assertIs(routing.fly, launcher)
        fly_exec.reconcile_run_leases(SimpleNamespace(remote_transport=routing, state_root=None))
        self.assertTrue(HostLease.held(self.state, host.name))
        with mock.patch.object(fly_exec, "load_hosts", return_value=[host]):
            fly_exec.reconcile_run_leases(SimpleNamespace(remote_transport=routing, state_root=self.state))
        self.assertFalse(HostLease.held(self.state, host.name))

    def test_any_turn_in_the_process_lets_go_of_a_finished_run(self):
        # 2026-11-06: the Brain launched two Builds, then its turns waited on
        # their finished runs through a different transport instance.
        from agentos.runner.host_lease import HostLease
        app = self.stub(machine("started"))
        launcher, host = self.transport(app), self.host()
        location = launcher.launch(host, self.request())
        fly_exec.release_finished_runs(self.state, [host])
        self.assertTrue(HostLease.held(self.state, host.name), "a live run keeps its host")
        (Path(location["run_dir"]) / "finish").write_text("")
        self.wait_status(self.transport(app), host, location, "succeeded")
        fly_exec.release_finished_runs(self.state, [host])
        self.assertFalse(HostLease.held(self.state, host.name))

    def claim(self, host, released_on_call=None):
        """Claim ``host`` for a turn while a run lease holds it; the run ends on that release call."""
        from agentos.oracle import remote_turn
        from agentos.runner.host_lease import HostLease
        run = HostLease(self.state, host.name)
        self.assertTrue(run.acquire(0.0))
        self.addCleanup(run.release)
        calls = []

        def release(root, hosts):
            self.assertEqual(root, self.state)
            calls.append(tuple(item.name for item in hosts))
            if len(calls) == released_on_call:
                run.release()
        turn = remote_turn.FlyOracleTransport(
            SimpleNamespace(engine_id="claude", model=None), host, state_root=self.state,
            fly=self.transport(self.stub(machine("started"))))
        with mock.patch.object(remote_turn, "release_finished_runs", side_effect=release):
            claimed = turn._claim_host("turn-key", 900)
        claimed[1].release()
        return claimed, calls

    def test_a_waiting_turn_takes_its_host_once_the_run_there_is_released(self):
        host = self.host()
        (claimed, lease), calls = self.claim(host, released_on_call=3)
        self.assertEqual(claimed.name, host.name)
        self.assertEqual(calls, [(host.name,)] * 3, "before waiting, then while waiting")
        self.assertEqual(self.elapsed, 2 * 30.0)

    def test_a_turn_still_gives_up_when_no_run_lets_go(self):
        from agentos.oracle.transport import OracleError
        with self.assertRaises(OracleError) as caught:
            self.claim(self.host())
        self.assertIn("busy for 900s", str(caught.exception.detail))
        self.assertGreaterEqual(self.elapsed, 900.0)

    def test_poll_retakes_the_lease_a_restart_dropped_while_the_run_lives(self):
        from agentos.runner.host_lease import HostLease
        app = self.stub(machine("started"))
        transport = self.transport(app)
        host = self.host()
        location = transport.launch(host, self.request())
        # A core restart closes every lease descriptor; the run keeps going.
        for lease in transport._run_leases.values():
            lease.release()
        transport._run_leases.clear()
        self.assertFalse(HostLease.held(self.state, host.name))
        self.assertEqual(transport.poll(host, location)["status"], "running")
        self.assertTrue(HostLease.held(self.state, host.name))
        (Path(location["run_dir"]) / "finish").write_text("")
        self.wait_status(transport, host, location, "succeeded")
        self.assertFalse(HostLease.held(self.state, host.name))

    def test_cancel_releases_the_host(self):
        from agentos.runner.host_lease import HostLease
        app = self.stub(machine("started"))
        transport = self.transport(app)
        host = self.host()
        location = transport.launch(host, self.request())
        self.assertTrue(HostLease.held(self.state, host.name))
        transport.cancel(host, location)
        self.assertFalse(HostLease.held(self.state, host.name))

    def test_launch_on_a_leased_host_is_refused_without_starting_a_run(self):
        from agentos.runner.host_lease import HostLease
        app = self.stub(machine("started"))
        transport = self.transport(app)
        host = self.host()
        other = HostLease(self.state, host.name)
        self.assertTrue(other.acquire(0.0))
        self.addCleanup(other.release)
        self.assertRefused("fly_exec.host_busy", transport.launch, host, self.request())
        self.assertEqual(app.execs(), [])

    def test_held_lease_keeps_the_machine_from_the_idle_stop(self):
        from agentos.runner.host_lease import HostLease
        app = self.stub(machine("started"))
        transport = self.transport(app)
        host = self.host()
        other = HostLease(self.state, host.name)
        self.assertTrue(other.acquire(0.0))
        self.addCleanup(other.release)
        self.now += fly_exec.IDLE_GRACE_SECONDS + 1
        self.assertEqual(transport.stop_idle([host])[0]["reason"], "busy")
        self.assertEqual(app.machines["m1machine"]["state"], "started")

    def test_oracle_turn_waits_for_the_host_and_refuses_when_it_stays_busy(self):
        from agentos.oracle.remote_turn import FlyOracleTransport
        from agentos.oracle.transport import OracleError
        from agentos.runner.host_lease import HostLease
        host = self.host()
        other = HostLease(self.state, host.name)
        self.assertTrue(other.acquire(0.0))
        self.addCleanup(other.release)
        delegate = SimpleNamespace(engine_id="claude", model=None, independent_review_eligible=True)
        fly = SimpleNamespace(_monotonic=lambda: self.elapsed, _sleep=self.advance,
                              remaining=lambda *unused: 10.0,
                              ensure_started=mock.Mock(side_effect=AssertionError("must not stage a turn")))
        transport = FlyOracleTransport(delegate, host, state_root=self.state, fly=fly)
        started = self.elapsed
        with self.assertRaises(OracleError) as caught, \
                mock.patch.object(transport, "_snapshot", return_value=b""):
            transport._run(["claude"], workdir=str(self.repo), prompt="x", timeout_seconds=5.0,
                           stream_path=None)
        self.assertEqual(caught.exception.code, "oracle.capacity_unavailable")
        self.assertIn("busy", str(caught.exception.detail))
        self.assertGreaterEqual(self.elapsed - started, 5.0)
        fly.ensure_started.assert_not_called()
        other.release()
        # Once the host is free the turn takes the lease itself and gives it
        # back when the turn ends, however it ends: here the snapshot of a
        # directory that is not a repository fails before any Machine call.
        with self.assertRaises(OracleError) as failed:
            transport._run(["claude"], workdir=str(self.repo), prompt="x", timeout_seconds=5.0,
                           stream_path=None)
        self.assertNotIn("busy", str(failed.exception.detail))
        self.assertFalse(HostLease.held(self.state, host.name))
        fly.ensure_started.assert_not_called()


class OracleHostRepinTest(FlyExecCase):
    """A repinned hosts.json reaches Oracle turns without a process restart
    (2026-10-30: the stale pin refused every turn with image_mismatch)."""

    def test_each_turn_uses_the_current_pin_from_hosts_json(self):
        import contextlib
        from agentos.oracle.remote_turn import FlyOracleTransport
        stale = self.host(name="fly-home")
        repinned = fly_entry(self.repo, name="fly-home")
        repinned["fly"]["image"] = IMAGE.replace("@sha256:", "-repinned@sha256:")
        (self.state / "hosts.json").write_text(json.dumps({"hosts": [repinned]}))
        seen = []
        delegate = SimpleNamespace(engine_id="claude", model=None, independent_review_eligible=True)
        delegate.run_turn = lambda **unused: seen.append(transport.host.fly.image) or SimpleNamespace(thread_id=None)
        fly = SimpleNamespace(deadline=lambda *unused: contextlib.nullcontext())
        transport = FlyOracleTransport(delegate, stale, state_root=self.state, fly=fly)
        transport.run_turn(thread_id=None)
        self.assertEqual(seen, [repinned["fly"]["image"]])

    def test_an_unreadable_or_silent_registry_keeps_the_built_hosts(self):
        import contextlib
        from agentos.oracle.remote_turn import FlyOracleTransport
        home = self.host(name="fly-home")
        seen = []
        delegate = SimpleNamespace(engine_id="claude", model=None, independent_review_eligible=True)
        delegate.run_turn = lambda **unused: seen.append(transport.host) or SimpleNamespace(thread_id=None)
        fly = SimpleNamespace(deadline=lambda *unused: contextlib.nullcontext())
        transport = FlyOracleTransport(delegate, home, state_root=self.state, fly=fly)
        for body in ("{not json", json.dumps({"hosts": [fly_entry(self.repo, name="fly-other")]})):
            (self.state / "hosts.json").write_text(body)
            transport.run_turn(thread_id=None)
        self.assertEqual(seen, [home, home])


class OracleHostSpreadTest(FlyExecCase):
    """Oracle turns spread over every fly host for the engine (2026-10-28:
    four planning jobs queued on the first Claude Machine while two others
    stayed stopped)."""

    def spread(self, oracle=()):
        from agentos.oracle.remote_turn import FlyOracleTransport
        hosts = [self.host(name=name, machine=machine,
                           **({"roles": ["oracle"]} if name in oracle else {}))
                 for name, machine in
                 (("fly-home", "e78400aa000001"), ("fly-two", "e78400aa000002"),
                                       ("fly-three", "e78400aa000003"))]
        delegate = SimpleNamespace(engine_id="claude", model=None, independent_review_eligible=True)
        placed = []

        def started(host, **unused):
            placed.append(host.name)
            raise RuntimeError("fixture stops after placement")
        fly = SimpleNamespace(_monotonic=lambda: self.elapsed, _sleep=self.advance,
                              remaining=lambda *unused: 10.0, placement_guard=mock.Mock(),
                              ensure_started=mock.Mock(side_effect=started))
        transport = FlyOracleTransport(delegate, hosts[0], state_root=self.state, fly=fly,
                                       alternates=hosts[1:])
        return transport, hosts, placed

    def place(self, transport, thread_id=None, prompt="x"):
        transport._turn.thread_id = thread_id
        with mock.patch.object(transport, "_snapshot", return_value=b""), \
                self.assertRaisesRegex(RuntimeError, "fixture stops"):
            transport._run(["claude"], workdir=str(self.repo), prompt=prompt, timeout_seconds=5.0,
                           stream_path=None)

    def hold(self, name):
        from agentos.runner.host_lease import HostLease
        lease = HostLease(self.state, name)
        self.assertTrue(lease.acquire(0.0))
        self.addCleanup(lease.release)
        return lease

    def test_a_new_turn_takes_the_first_free_host_in_declared_order(self):
        transport, hosts, placed = self.spread()
        self.place(transport)
        self.hold("fly-home")
        self.place(transport)
        self.hold("fly-two")
        self.place(transport)
        self.assertEqual(placed, ["fly-home", "fly-two", "fly-three"])

    def test_every_host_busy_waits_for_the_home_host_as_before(self):
        from agentos.oracle.transport import OracleError
        transport, hosts, placed = self.spread()
        for host in hosts:
            self.hold(host.name)
        transport._turn.thread_id = None
        with mock.patch.object(transport, "_snapshot", return_value=b""), \
                self.assertRaises(OracleError) as caught:
            transport._run(["claude"], workdir=str(self.repo), prompt="x", timeout_seconds=5.0,
                           stream_path=None)
        self.assertIn("fly host fly-home busy", str(caught.exception.detail))
        self.assertEqual(placed, [])

    def test_a_resumed_conversation_returns_to_its_session_host(self):
        from agentos.oracle.remote_turn import SESSION_HOSTS, session_key
        transport, hosts, placed = self.spread()
        self.place(transport, thread_id="legacy-thread")
        directory = self.state / SESSION_HOSTS
        directory.mkdir(parents=True, exist_ok=True)
        (directory / f"{session_key('claude', 'moved-thread')}.json").write_text(
            json.dumps({"host": "fly-three"}))
        self.place(transport, thread_id="moved-thread")
        self.assertEqual(placed, ["fly-home", "fly-three"],
                         "an unrecorded session stays on home; a recorded one returns to its host")
        transport._turn.host = hosts[2]
        transport._remember_session(session_key("claude", "new-thread"))
        self.assertEqual(json.loads((directory / f"{session_key('claude', 'new-thread')}.json")
                                    .read_text())["host"], "fly-three")

    def test_a_live_turn_for_the_same_request_keeps_its_host(self):
        from agentos.oracle.remote_turn import TURN_RECORDS, turn_key
        transport, hosts, placed = self.spread()
        files, argv = transport._remote_argv(["claude"], str(self.repo))
        key = turn_key({"engine": "claude", "argv": argv, "prompt": "x", "files": files,
                        "session_key": None}, b"")
        records = self.state / TURN_RECORDS
        records.mkdir(parents=True, exist_ok=True)
        (records / f"{key}.json").write_text(json.dumps({"host": "fly-three", "launched_at": time.time()}))
        (records / ("0" * 64 + ".json")).write_text(json.dumps({"host": "fly-two", "launched_at": time.time()}))
        self.hold("fly-home")
        self.place(transport)
        self.assertEqual(placed, ["fly-three"], "the same request is adopted where it still runs")
        from agentos.oracle.transport import OracleError
        transport._turn.thread_id = None
        with mock.patch.object(transport, "_snapshot", return_value=b""), \
                self.assertRaises(OracleError) as caught:
            transport._run(["claude"], workdir=str(self.repo), prompt="another request",
                           timeout_seconds=5.0, stream_path=None)
        self.assertIn("fly host fly-home busy", str(caught.exception.detail),
                      "a Machine that may still run a recorded turn is never doubled up")
        self.assertEqual(placed, ["fly-three"])

    def test_an_extra_host_that_failed_a_turn_sits_out_new_turns(self):
        from agentos.oracle.remote_turn import HOST_COOLDOWN
        from agentos.oracle.transport import OracleError
        transport, hosts, placed = self.spread()
        self.hold("fly-home")
        transport.fly.ensure_started.side_effect = OracleError("oracle.transport_unavailable", "fixture")
        transport._turn.thread_id = None
        with mock.patch.object(transport, "_snapshot", return_value=b""), self.assertRaises(OracleError):
            transport._run(["claude"], workdir=str(self.repo), prompt="x", timeout_seconds=5.0,
                           stream_path=None)
        self.assertTrue((self.state / HOST_COOLDOWN / "fly-two.json").is_file())
        transport.fly.ensure_started.side_effect = lambda host, **unused: (
            placed.append(host.name), (_ for _ in ()).throw(RuntimeError("fixture stops")))[1]
        self.place(transport)
        self.assertEqual(placed, ["fly-three"], "fly-two sits out; the next free host takes the turn")

    def test_an_oracle_role_home_never_spreads_to_a_host_without_the_role(self):
        from agentos.oracle.transport import OracleError
        transport, hosts, placed = self.spread(oracle=("fly-home",))
        self.hold("fly-home")
        transport._turn.thread_id = None
        with mock.patch.object(transport, "_snapshot", return_value=b""), \
                self.assertRaises(OracleError) as caught:
            transport._run(["claude"], workdir=str(self.repo), prompt="x", timeout_seconds=5.0,
                           stream_path=None)
        self.assertIn("fly host fly-home busy", str(caught.exception.detail))
        self.assertEqual(placed, [], "free Build hosts stay untouched")

    def test_a_busy_oracle_role_home_spreads_to_the_next_oracle_role_host(self):
        transport, hosts, placed = self.spread(oracle=("fly-home", "fly-three"))
        self.hold("fly-home")
        self.place(transport)
        self.assertEqual(placed, ["fly-three"], "fly-two has no oracle role and is skipped")

    def test_an_oracle_role_home_still_resumes_on_the_recorded_session_host(self):
        from agentos.oracle.remote_turn import SESSION_HOSTS, session_key
        transport, hosts, placed = self.spread(oracle=("fly-home",))
        directory = self.state / SESSION_HOSTS
        directory.mkdir(parents=True, exist_ok=True)
        (directory / f"{session_key('claude', 'build-thread')}.json").write_text(
            json.dumps({"host": "fly-two"}))
        self.place(transport, thread_id="build-thread")
        self.assertEqual(placed, ["fly-two"])

    def session_on(self, thread_id, host):
        from agentos.oracle.remote_turn import SESSION_HOSTS, session_key
        directory = self.state / SESSION_HOSTS
        directory.mkdir(parents=True, exist_ok=True)
        (directory / f"{session_key('claude', thread_id)}.json").write_text(json.dumps({"host": host}))

    def claim(self, transport, thread_id, *, timeout=600.0, prompt="x"):
        """Run one turn up to its placement; return the OracleError it raised instead, if any."""
        from agentos.oracle.transport import OracleError
        transport._turn.thread_id = thread_id
        with mock.patch.object(transport, "_snapshot", return_value=b""):
            try:
                transport._run(["claude"], workdir=str(self.repo), prompt=prompt,
                               timeout_seconds=timeout, stream_path=None)
            except OracleError as error:
                return error
            except RuntimeError as error:
                self.assertIn("fixture stops", str(error))
        return None

    def test_a_busy_session_host_yields_to_a_free_host_after_thirty_seconds(self):
        from agentos.oracle import remote_turn
        from agentos.runner.host_lease import HostLease
        transport, hosts, placed = self.spread()
        self.session_on("busy-thread", "fly-home")
        self.hold("fly-home")  # a Build holds the session's Machine
        started = self.elapsed
        with remote_turn.session_replay() as handoff:
            error = self.claim(transport, "busy-thread")
            self.assertEqual(error.code, remote_turn.SESSION_HOST_BUSY)
            waited = self.elapsed - started
            self.assertGreaterEqual(waited, remote_turn.SESSION_AFFINITY_SECONDS)
            self.assertLess(waited, remote_turn.SESSION_AFFINITY_SECONDS + 1)
            self.assertEqual(placed, [], "nothing is staged on the busy session host")
            self.assertEqual(handoff.host.name, "fly-two")
            # The free host is held for the fresh session: nobody takes it in between.
            self.assertFalse(HostLease(self.state, "fly-two").acquire(0.0))
            self.assertIsNone(self.claim(transport, None, prompt="replay and current reply"))
        self.assertEqual(placed, ["fly-two"])
        self.assertFalse(HostLease.held(self.state, "fly-two"), "the turn lets the host go")
        self.assertEqual(json.loads((self.state / remote_turn.SESSION_HOSTS / (
            remote_turn.session_key("claude", "busy-thread") + ".json")).read_text())["host"],
            "fly-home", "the old session keeps its record")

    def test_an_unclaimed_hand_off_is_released_and_used_once(self):
        from agentos.oracle import remote_turn
        from agentos.runner.host_lease import HostLease
        transport, hosts, placed = self.spread()
        self.session_on("busy-thread", "fly-home")
        self.hold("fly-home")
        with remote_turn.session_replay() as handoff:
            self.assertEqual(self.claim(transport, "busy-thread").code, remote_turn.SESSION_HOST_BUSY)
            self.assertTrue(HostLease.held(self.state, "fly-two"))
            # A second resume in the same block (a schema repair) waits for its host.
            self.session_on("repair-thread", "fly-three")
            self.hold("fly-three")
            error = self.claim(transport, "repair-thread", timeout=45.0)
            self.assertEqual(error.code, remote_turn.CAPACITY_UNAVAILABLE)
            self.assertIsNotNone(handoff.host)
        self.assertFalse(HostLease.held(self.state, "fly-two"))
        self.assertEqual(placed, [])

    def test_a_resume_without_a_replay_waits_for_its_session_host(self):
        from agentos.oracle import remote_turn
        transport, hosts, placed = self.spread()
        self.session_on("busy-thread", "fly-home")
        self.hold("fly-home")
        started = self.elapsed
        error = self.claim(transport, "busy-thread", timeout=90.0)
        self.assertEqual(error.code, remote_turn.CAPACITY_UNAVAILABLE)
        self.assertIn("fly host fly-home busy", str(error.detail))
        self.assertGreaterEqual(self.elapsed - started, 90.0)
        self.assertEqual(placed, [])

    def test_the_alternate_keeps_role_cooldown_and_live_turn_rules(self):
        from agentos.oracle import remote_turn
        transport, hosts, placed = self.spread(oracle=("fly-home", "fly-three"))
        self.session_on("busy-thread", "fly-home")
        self.hold("fly-home")
        cooldown = self.state / remote_turn.HOST_COOLDOWN
        cooldown.mkdir(parents=True)
        (cooldown / "fly-three.json").write_text(json.dumps({"until": time.time() + 600}))
        with remote_turn.session_replay() as handoff:
            error = self.claim(transport, "busy-thread", timeout=75.0)
            self.assertEqual(error.code, remote_turn.CAPACITY_UNAVAILABLE,
                             "fly-two has no oracle role and fly-three is cooling")
            self.assertIsNone(handoff.host)
        (cooldown / "fly-three.json").unlink()
        records = self.state / remote_turn.TURN_RECORDS
        records.mkdir(parents=True)
        (records / ("0" * 64 + ".json")).write_text(
            json.dumps({"host": "fly-three", "launched_at": time.time()}))
        with remote_turn.session_replay() as handoff:
            error = self.claim(transport, "busy-thread", timeout=75.0)
            self.assertEqual(error.code, remote_turn.CAPACITY_UNAVAILABLE,
                             "a Machine that may still run a recorded turn is never doubled up")
        (records / ("0" * 64 + ".json")).unlink()
        with remote_turn.session_replay() as handoff:
            self.assertEqual(self.claim(transport, "busy-thread").code, remote_turn.SESSION_HOST_BUSY)
            self.assertEqual(handoff.host.name, "fly-three")
        self.assertEqual(placed, [])

    def test_a_live_exact_request_waits_for_its_recorded_host_even_with_a_replay(self):
        from agentos.oracle import remote_turn
        transport, hosts, placed = self.spread()
        files, argv = transport._remote_argv(["claude"], str(self.repo))
        key = remote_turn.turn_key({"engine": "claude", "argv": argv, "prompt": "x", "files": files,
                                    "session_key": remote_turn.session_key("claude", "adopted")}, b"")
        records = self.state / remote_turn.TURN_RECORDS
        records.mkdir(parents=True)
        record = json.dumps({"host": "fly-three", "launched_at": time.time()})
        (records / f"{key}.json").write_text(record)
        self.session_on("adopted", "fly-three")
        build = self.hold("fly-three")
        started = self.elapsed
        with remote_turn.session_replay() as handoff:
            error = self.claim(transport, "adopted", timeout=120.0)
            self.assertEqual(error.code, "oracle.transport_unavailable")
            self.assertIn("fly host fly-three busy", str(error.detail))
            self.assertIsNone(handoff.host, "no alternate is held for an adopted turn")
        self.assertGreaterEqual(self.elapsed - started, 120.0)
        self.assertEqual(placed, [])
        self.assertEqual((records / f"{key}.json").read_text(), record, "the adoption record survives")
        build.release()
        with remote_turn.session_replay():
            self.assertIsNone(self.claim(transport, "adopted"))
        self.assertEqual(placed, ["fly-three"])

    def test_a_waiting_new_turn_takes_whichever_host_frees_first(self):
        from agentos.oracle import remote_turn
        from agentos.runner.host_lease import HostLease
        transport, hosts, placed = self.spread()
        leases = {host.name: self.hold(host.name) for host in hosts}
        sleep = transport.fly._sleep

        def build_ends(seconds):
            sleep(seconds)
            if self.elapsed >= 40:
                leases["fly-three"].release()
        transport.fly._sleep = build_ends
        started = self.elapsed
        self.assertIsNone(self.claim(transport, None))
        self.assertEqual(placed, ["fly-three"], "the turn does not wait out the home host's Build")
        self.assertLess(self.elapsed - started, 40 + remote_turn.RUN_RELEASE_SECONDS + 1)
        self.assertFalse(HostLease.held(self.state, "fly-three"))


class OracleRoleTransportTest(FlyExecCase):
    """Oracle turns go first to a fly host declaring ``"roles": ["oracle"]``,
    wherever it sits in the declaration."""

    def select(self, hosts):
        from agentos.oracle.transport import select_cli_transport
        return select_cli_transport("claude", hosts=hosts, state_root_path=self.state,
                                    fly=SimpleNamespace())

    def test_the_oracle_role_host_declared_second_is_the_primary(self):
        first = self.host(name="fly-claude", machine="e78400aa000001")
        second = self.host(name="fly-claude-brain", machine="e78400aa000002")
        third = self.host(name="fly-claude-three", machine="e78400aa000003")
        oracle = self.host(name="fly-claude-brain", machine="e78400aa000002", roles=["oracle"])
        transport = self.select([first, oracle, third])
        self.assertEqual(transport.host.name, "fly-claude-brain")
        self.assertEqual([host.name for host in transport._alternates],
                         ["fly-claude", "fly-claude-three"])
        transport = self.select([first, second, third])
        self.assertEqual(transport.host.name, "fly-claude", "no role: the first declared host")
        self.assertEqual([host.name for host in transport._alternates],
                         ["fly-claude-brain", "fly-claude-three"])


class RunLeaseReconciliationTest(FlyExecCase):
    """A run that ends without the service polling it must not keep the
    host leased: the housekeeping tick asks the Machine and lets go."""

    def test_idle_tick_releases_the_lease_of_a_run_that_ended_unpolled(self):
        from agentos.runner.host_lease import HostLease
        app = self.stub(machine("started"))
        transport = self.transport(app)
        host = self.host()
        location = transport.launch(host, self.request())
        self.assertTrue(HostLease.held(self.state, host.name))
        (Path(location["run_dir"]) / "finish").write_text("")
        # The run finishes on the Machine; the service never polls again.
        wait_until(lambda: (Path(location["run_dir"]) / "outcome").is_file() or None,
                   describe="run outcome written")
        self.now += fly_exec.IDLE_GRACE_SECONDS + 1
        transport.stop_idle([host])
        # The lease is gone; the Machine itself still waits for its
        # uncollected candidate, which is the existing idle rule.
        self.assertFalse(HostLease.held(self.state, host.name))

    def test_idle_tick_keeps_the_lease_while_the_run_lives(self):
        from agentos.runner.host_lease import HostLease
        app = self.stub(machine("started"))
        transport = self.transport(app)
        host = self.host()
        transport.launch(host, self.request())
        self.now += fly_exec.IDLE_GRACE_SECONDS + 1
        self.assertEqual(transport.stop_idle([host])[0]["reason"], "busy")
        self.assertTrue(HostLease.held(self.state, host.name))

    def test_stopped_machine_releases_every_run_lease(self):
        from agentos.runner.host_lease import HostLease
        app = self.stub(machine("started"))
        transport = self.transport(app)
        host = self.host()
        transport.launch(host, self.request())
        app.machines["m1machine"]["state"] = "stopped"
        transport.stop_idle([host])
        self.assertFalse(HostLease.held(self.state, host.name))


class NativeLeasedFlyPlacementTest(NativeGraphCase):
    """Native admission and selection distinguish leased hosts from missing ones."""

    def setUp(self):
        from agentos import policy

        super().setUp()
        self.state = self.root / "state"
        self.state.mkdir()
        store = policy.PolicyStore(self.state / "policy.json", graph=self.graph)
        self.enterContext(mock.patch.object(policy, "_store", return_value=store))

    def _native_context(self, *, remote_only=True, host_count=2):
        from tests.factories import make_application_context
        hosts = []
        for index, name in enumerate(("fly-z", "fly-a")[:host_count]):
            entry = fly_entry("/srv/repo", name=name, machine=f"{index + 1:014x}",
                              engines=["stub"], engine_slots={"stub": 2})
            entry["fly"]["volume"] = f"vol_worker{index}"
            hosts.append(RemoteHost.from_dict(entry))
        from agentos.storage.blobs import BlobStore
        from agentos.storage.service import PostgresServicePersistence
        persistence = PostgresServicePersistence(
            self.graph, blobs=BlobStore(self.root / "blobs"), notification_channels=[],
            host=self.identities.host(self.scope.workspace, "native graph fixture"))
        self.addCleanup(persistence.notifier.close)
        context = make_application_context(
            self.graph, self.state,
            engines={"stub": SimpleNamespace(remote_only=remote_only)},
            remote_transport=mock.Mock(), remote_hosts=hosts, persistence=persistence)
        payload = {"engine": "stub", "repository": {"slug": "owner/repo"}}
        return context, hosts, payload

    def _hold(self, context, host):
        from agentos.runner.host_lease import HostLease
        lease = HostLease(context.state_root, host.name)
        self.assertTrue(lease.acquire(0.0))
        self.addCleanup(lease.release)
        return lease

    def _native_selection(self, context, payload, *, unbound=frozenset()):
        from agentos.storage import service_launch
        service = context.service

        def score(mission_id, engine, payload, running, **kwargs):
            return service._eligible_remote(
                engine, running, platform_requirement=payload.get("platform_requirement"), **kwargs)

        with mock.patch.object(service_launch, "unbound_hosts", return_value=unbound) as binding, \
                mock.patch.object(service, "_select_remote_with_canary", side_effect=score) as canary:
            result = service_launch.select_host(
                service, "mission", payload["engine"], payload,
                SimpleNamespace(running_by_host=MappingProxyType({})))
        binding.assert_called_once()
        self.assertEqual(canary.call_args.kwargs["exclude"], unbound)
        return result

    def test_native_leased_reason_uses_registry_order_and_capacity_code(self):
        from agentos.storage.service_launch import placement_blocker
        context, hosts, payload = self._native_context()
        # Acquire in reverse order so lock acquisition cannot determine the reason.
        for host in reversed(hosts):
            self._hold(context, host)
        expected = "queued: engine stub host fly-z leased by a running turn or run"
        linux = {"os": "linux", "architecture": "x86_64",
                 "minimum_version": None, "capabilities": []}
        for requirement in (None, linux):
            with self.subTest(requirement=requirement):
                payload["platform_requirement"] = requirement
                self.assertEqual(placement_blocker(context.service, payload), expected)
                self.assertEqual(self._native_selection(context, payload), (None, expected))
        self.assertEqual(admission_mod.AdmissionController._blocker_code(expected), "engine_capacity")
        context.service.engines["stub"] = object()
        with mock.patch.object(context.service, "_runs_locally", return_value=False):
            self.assertEqual(placement_blocker(context.service, payload), expected)
            self.assertEqual(self._native_selection(context, payload), (None, expected))
        context.remote_transport.probe.assert_not_called()

    def test_native_missing_engine_keeps_unresolved_reason(self):
        from agentos.storage.service_launch import placement_blocker
        context, hosts, payload = self._native_context()
        for host in hosts:
            self._hold(context, host)
        payload["engine"] = "missing"
        context.service.engines["missing"] = SimpleNamespace(remote_only=True)
        expected = ("queued: no host advertises engine missing "
                    "(no local CLI and no Fly host is available)")
        self.assertEqual(placement_blocker(context.service, payload), expected)
        self.assertEqual(self._native_selection(context, payload), (None, expected))
        self.assertEqual(admission_mod.AdmissionController._blocker_code(expected),
                         "platform_infrastructure_unresolved")

    def test_native_incompatible_hosts_keep_unresolved_reason_even_if_leased(self):
        from agentos.storage.service_launch import placement_blocker
        context, hosts, payload = self._native_context(host_count=1)
        payload["platform_requirement"] = {
            "os": "darwin", "architecture": "arm64",
            "minimum_version": None, "capabilities": []}
        expected = ("queued: no host advertises engine stub "
                    "(no local CLI and no Fly host is available)")
        for leased in (False, True):
            with self.subTest(leased=leased):
                if leased:
                    for host in hosts:
                        self._hold(context, host)
                self.assertEqual(placement_blocker(context.service, payload), expected)
                self.assertEqual(self._native_selection(context, payload), (None, expected))
        self.assertEqual(admission_mod.AdmissionController._blocker_code(expected),
                         "platform_infrastructure_unresolved")

    def test_native_undeclared_platform_needs_remote_only_engine_for_fly(self):
        from agentos.storage.service_launch import placement_blocker
        context, hosts, payload = self._native_context(remote_only=False)
        for host in hosts:
            self._hold(context, host)
        with mock.patch.object(context.service, "_runs_locally", return_value=False):
            self.assertEqual(placement_blocker(context.service, payload),
                             "queued: no host advertises platform requirement unavailable")
            self.assertEqual(self._native_selection(context, payload),
                             (None, "queued: no eligible host advertises platform requirement unavailable"))

    def test_native_selection_leased_reason_excludes_unbound_hosts(self):
        context, hosts, payload = self._native_context()
        leases = [self._hold(context, host) for host in hosts]
        first_unbound = frozenset({(hosts[0].name, "stub")})
        self.assertEqual(self._native_selection(context, payload, unbound=first_unbound),
                         (None, "queued: engine stub host fly-a leased by a running turn or run"))
        all_unbound = first_unbound | {(hosts[1].name, "stub")}
        self.assertEqual(self._native_selection(context, payload, unbound=all_unbound),
                         (None, "queued: no host advertises engine stub "
                          "(no local CLI and no Fly host is available)"))
        # A free but unbound host must also stay out of the actual scorer.
        leases[0].release()
        self.assertEqual(self._native_selection(context, payload, unbound=first_unbound),
                         (None, "queued: engine stub host fly-a leased by a running turn or run"))
        context.remote_transport.probe.assert_not_called()


class LeasedHostBlockerCodeTest(unittest.TestCase):
    def test_leased_host_is_capacity_and_missing_host_is_unresolved(self):
        for reason, code in (
            ("queued: engine stub host fly-z leased by a running turn or run",
             "engine_capacity"),
            ("queued: no host advertises engine stub "
             "(no local CLI and no Fly host is available)",
             "platform_infrastructure_unresolved"),
            ("queued: no host advertises platform requirement unavailable",
             "platform_infrastructure_unresolved"),
        ):
            with self.subTest(reason=reason):
                self.assertEqual(admission_mod.AdmissionController._blocker_code(reason), code)


TOOLS = ({"name": "read_board", "description": "Read the board.",
          "inputSchema": {"type": "object"}, "annotations": {"readOnlyHint": True}},
         {"name": "post_note", "description": "Post one note.", "inputSchema": {"type": "object"}})
#: This installation's MCP ``tools/list`` catalog. No engine is handed it, so
#: it is never a launch input; fixtures keep it unrelated to the prepared set.
CATALOG = [{"name": "list_missions", "description": "List every mission.", "inputSchema": {}}]


@dataclass(frozen=True)
class ToolPreparedRun(PreparedRun):
    """A prepared launch configuration that supplies its engine tool descriptions."""
    tool_descriptions: tuple = ()


class PreparingAdapter:
    """A disposable engine adapter: its preparation may run a side effect."""

    def __init__(self, tools=TOOLS, during_prepare=None, spawn_gap_seconds=0.0):
        self.tools = tuple(dict(tool) for tool in tools)
        self.during_prepare = during_prepare
        self.spawn_gap_seconds = spawn_gap_seconds
        self.prepared = None

    def prepare_run(self, context):
        if self.during_prepare is not None:
            self.during_prepare()
        self.prepared = ToolPreparedRun(
            argv=("/bin/true",), environment={"PATH": "/usr/bin:/bin"},
            spawn_gap_seconds=self.spawn_gap_seconds, tool_descriptions=self.tools)
        return self.prepared


class ConfigurationSnapshotTest(NativeGraphCase):
    """A Build launch binds its skills and tool descriptions to one snapshot."""

    def setUp(self):
        super().setUp()
        self.launches = 0
        self.worktree = self.root / "worktree"
        self.skill = self.worktree / ".claude/skills/release/SKILL.md"
        self.skill.parent.mkdir(parents=True)
        self.skill.write_text("Release through the gate.\n")
        (self.worktree / ".agents/skills/review").mkdir(parents=True)
        (self.worktree / ".agents/skills/review/SKILL.md").write_text("Review first.\n")
        (self.worktree / "README.md").write_text("not a skill\n")
        catalog = mock.patch("agentos.mcp.tool_descriptors", return_value=[dict(tool) for tool in CATALOG])
        self.catalog = catalog.start()
        self.addCleanup(catalog.stop)

    def capture(self, files=None, tools=TOOLS):
        files = worktree_skill_files(self.worktree) if files is None else files
        return capture_configuration_snapshot(
            files, tools, skills_binding=skill_snapshot(files),
            tool_descriptions_binding=tool_description_snapshot(tools))

    def test_combined_digest_is_deterministic_and_moves_with_either_source(self):
        files = worktree_skill_files(self.worktree)
        self.assertEqual(sorted(files), [".agents/skills/review/SKILL.md",
                                         ".claude/skills/release/SKILL.md"])
        first = self.capture(files)
        self.assertEqual(set(first), {"schema", "skills", "tool_descriptions", "digest"})
        self.assertRegex(first["digest"], r"^sha256:[0-9a-f]{64}$")
        self.assertEqual(first, self.capture(dict(reversed(list(files.items()))), list(reversed(TOOLS))))
        self.assertEqual(first, bind_configuration_snapshot(skill_snapshot(files), tool_description_snapshot(TOOLS)))
        self.skill.write_text("Release without the gate.\n")
        moved_skill = self.capture()
        moved_tool = self.capture(files, [{**TOOLS[0], "description": "Read every board."}, TOOLS[1]])
        self.assertNotEqual(moved_skill["skills"], first["skills"])
        self.assertEqual(moved_skill["tool_descriptions"], first["tool_descriptions"])
        self.assertEqual(moved_tool["skills"], first["skills"])
        self.assertNotEqual(moved_tool["tool_descriptions"], first["tool_descriptions"])
        self.assertEqual(len({first["digest"], moved_skill["digest"], moved_tool["digest"]}), 3)

    def test_inputs_mixed_before_capture_are_refused_naming_both_digests(self):
        original = worktree_skill_files(self.worktree)
        bound_skills, bound_tools = skill_snapshot(original), tool_description_snapshot(TOOLS)
        self.skill.write_text("Skills from another snapshot.\n")
        moved_files = worktree_skill_files(self.worktree)
        moved_tools = [TOOLS[0], {**TOOLS[1], "description": "Post every note."}]
        for source, files, tools in (("skills", moved_files, TOOLS), ("tool_descriptions", original, moved_tools)):
            with self.subTest(source=source), self.assertRaises(ConfigurationSnapshotError) as raised:
                capture_configuration_snapshot(files, tools, skills_binding=bound_skills,
                                               tool_descriptions_binding=bound_tools)
            self.assertEqual(raised.exception.code, SNAPSHOT_MIXED)
            detail = raised.exception.detail
            self.assertEqual(detail["skills"], skill_snapshot(files)["digest"])
            self.assertEqual(detail["tool_descriptions"], tool_description_snapshot(tools)["digest"])
            self.assertEqual(detail["bound"], {"skills": bound_skills["digest"],
                                               "tool_descriptions": bound_tools["digest"]})
            for digest in (detail["skills"], detail["tool_descriptions"]):
                self.assertIn(digest, str(raised.exception))
        # A combined digest over a mixed pair is not consistency: the
        # supplied skills still fail to reproduce it at the invocation boundary.
        hashed_pair = bind_configuration_snapshot(bound_skills, bound_tools)
        with self.assertRaises(ConfigurationSnapshotError) as raised:
            verify_configuration_snapshot(hashed_pair, worktree_skill_files(self.worktree), TOOLS)
        self.assertEqual(raised.exception.code, SNAPSHOT_MIXED)
        self.assertIn(hashed_pair["digest"], str(raised.exception))

    def test_missing_and_unverifiable_bindings_are_refused(self):
        files = worktree_skill_files(self.worktree)
        skills, tools = skill_snapshot(files), tool_description_snapshot(TOOLS)
        for skills_binding, tools_binding, code in (
                (None, tools, SNAPSHOT_MISSING), (skills, None, SNAPSHOT_MISSING),
                ({**skills, "entries": {}}, tools, SNAPSHOT_UNVERIFIABLE),
                (skills, {**tools, "source": "skills"}, SNAPSHOT_UNVERIFIABLE),
                ({**skills, "revision": "a" * 40}, tools, SNAPSHOT_UNVERIFIABLE)):
            with self.subTest(code=code), self.assertRaises(ConfigurationSnapshotError) as raised:
                capture_configuration_snapshot(files, TOOLS, skills_binding=skills_binding,
                                               tool_descriptions_binding=tools_binding)
            self.assertEqual(raised.exception.code, code)
        binding = bind_configuration_snapshot(skills, tools)
        self.assertEqual(checked_configuration_binding(binding), binding)
        for altered in ({**binding, "skills": tools["digest"]}, {**binding, "digest": skills["digest"]},
                        {key: value for key, value in binding.items() if key != "skills"},
                        {**binding, "configuration": {"revision": "a" * 40}}):
            with self.assertRaises(ConfigurationSnapshotError):
                checked_configuration_binding(altered)

    def test_unverifiable_skill_inputs_are_refused(self):
        outside = self.worktree / ".claude/skills/leak"
        outside.symlink_to("../../README.md")
        with self.assertRaises(ConfigurationSnapshotError) as raised:
            worktree_skill_files(self.worktree)
        self.assertEqual(raised.exception.code, SNAPSHOT_UNVERIFIABLE)
        outside.unlink()
        outside.symlink_to("../../.agents/skills/review")
        self.assertEqual(worktree_skill_files(self.worktree)[".claude/skills/leak"],
                         "link:../../.agents/skills/review")
        with self.assertRaises(ConfigurationSnapshotError):
            tool_description_snapshot([TOOLS[0], TOOLS[0]])

    def test_binding_hashes_the_prepared_tool_descriptions_not_the_installation_catalog(self):
        def bound(adapter):
            prepared = adapter.prepare_run(None)
            return prepared_configuration_snapshot(
                self.worktree, prepared, skill_snapshot(worktree_skill_files(self.worktree)))
        first = bound(PreparingAdapter())
        self.assertEqual(first["tool_descriptions"], tool_description_snapshot(TOOLS)["digest"])
        self.assertNotEqual(first["tool_descriptions"], tool_description_snapshot(CATALOG)["digest"])
        self.catalog.return_value = [{**CATALOG[0], "description": "List no mission."}]
        self.assertEqual(bound(PreparingAdapter()), first)
        self.catalog.return_value = [dict(tool) for tool in CATALOG]
        moved = bound(PreparingAdapter([{**TOOLS[0], "description": "Write the board."}, TOOLS[1]]))
        self.assertNotEqual(moved["tool_descriptions"], first["tool_descriptions"])
        self.assertNotEqual(moved["digest"], first["digest"])
        self.assertEqual(moved["skills"], first["skills"])
        # A prepared run that supplies no descriptions binds the empty set,
        # never the catalog; one that supplies a non-list is unverifiable.
        plain = PreparedRun(argv=("/bin/true",), environment={})
        self.assertEqual(prepared_tool_descriptions(plain), [])
        self.assertEqual(prepared_configuration_snapshot(
            self.worktree, plain, skill_snapshot(worktree_skill_files(self.worktree)))["tool_descriptions"],
            tool_description_snapshot([])["digest"])
        with self.assertRaises(ConfigurationSnapshotError):
            prepared_tool_descriptions(SimpleNamespace(tool_descriptions="read_board"))

    def launch(self, adapter, *, worktree=None, gate=None):
        from agentos.runner.process import ProcessHandle, RunPaths
        from agentos.runner.worktrees import WorktreeAllocation
        from agentos.service import ServiceError
        self.launches += 1
        service = self.make_service(engines={"plain": adapter})
        mission = self.mission(f"mission-snapshot-{self.launches}", goal="test")
        self.advance(mission.id, ("APPROVED", "approve"))
        allocation = WorktreeAllocation(
            run_id="alloc", repository_root=self.root.as_posix(), base_commit="a" * 40,
            branch_name="agentos/test", created_at="now",
            worktree_path=(worktree or self.worktree).as_posix())

        def started(**kwargs):
            return ProcessHandle("pending", 123, RunPaths(kwargs["run_dir"]))
        with mock.patch.object(service.executor, "launch", side_effect=started) as engine, \
                mock.patch.object(service, "_set_state"), \
                mock.patch("agentos.service.gated_spawn", side_effect=gate):
            try:
                run = service._launch_engine(mission_id=mission.id, payload={"engine": "plain"},
                                             allocation=allocation, prompt="hello")
                return self.graph.require(run.id), engine
            except ServiceError as refusal:
                return refusal, engine

    def test_matching_local_launch_records_the_combined_digest(self):
        expected = self.capture()
        run, engine = self.launch(PreparingAdapter())
        engine.assert_called_once()
        self.assertEqual(run.payload["configuration_snapshot"], expected)
        self.assertEqual(self.catalog.call_count, 0)

    def test_mixed_local_snapshot_never_invokes_the_engine(self):
        bound = self.capture()

        def move_skill():
            self.skill.write_text("Changed while the launch was prepared.\n")

        def move_tools_at_the_gate(*, spawn, **_kwargs):
            # Between binding and invocation the prepared descriptions move.
            adapter.tools[0]["description"] = "Write the board."
            return spawn(), 0.0
        for source in ("skills", "tool_descriptions"):
            with self.subTest(source=source):
                self.skill.write_text("Release through the gate.\n")
                adapter = (PreparingAdapter(during_prepare=move_skill) if source == "skills"
                           else PreparingAdapter(spawn_gap_seconds=1.0))
                refusal, engine = self.launch(
                    adapter, gate=move_tools_at_the_gate if source == "tool_descriptions" else None)
                engine.assert_not_called()
                self.assertEqual(refusal.code, "run.configuration_snapshot_mixed")
                observed = {
                    "skills": skill_snapshot(worktree_skill_files(self.worktree))["digest"],
                    "tool_descriptions": tool_description_snapshot(adapter.tools)["digest"],
                }
                for name, digest in observed.items():
                    self.assertIn(digest, str(refusal))
                    self.assertIn(bound[name], str(refusal))
                    self.assertEqual(digest == bound[name], name != source)

    def test_missing_prepared_worktree_is_refused_before_preparation(self):
        adapter = PreparingAdapter(during_prepare=lambda: self.fail("prepared without a snapshot"))
        refusal, engine = self.launch(adapter, worktree=self.root / "absent")
        engine.assert_not_called()
        self.assertEqual(refusal.code, "run.configuration_snapshot_missing")
