"""The hosted core's own release path (agentos/core_release.py) over fakes.

No flyctl, no Machines API, no git: the fakes answer every subprocess and
HTTP call and record them. Covers the policy gate, the build and watcher
hand-off for a green commit, the parks and deferrals that must never build,
the watcher's health observation and rollback, and the attestation and
evidence the finalizer writes after the restart.
"""

from __future__ import annotations

from datetime import datetime, timezone
import fcntl
import io
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

from agentos import assurance_suite, core_release
from agentos.core_release import (
    ASSURANCE_HOLD_KEY, CoreReleaser, EXIT_CODES, INSTRUCTION_VAR, INTERVAL_KEY, PENDING_NAME, POLICY_KEY,
    PROTECTED_ENFORCED_NAME, REPOSITORY_VAR, VERDICT_KEY, watch)
from agentos.deploy import (
    ACTIVATION_LOCK_WAIT_SECONDS, DELIVERY_INTENT_WINDOW_SECONDS, DEPLOY_CHECKOUT_NAME, DeployConfig,
    DeployError, FLY_CORE_CONFIG, FLY_GATE_APP_VAR, FLY_GATE_REGION_VAR, deployment_transaction)
from agentos.runner.fly_gate import MachinesApi
from agentos.runner.worker_contract import CHECK_CELL_MODULES
from tests.test_continuous_deploy import (
    committed_assurance_git, lock_wait_clock, retry_attempt, retry_in_flight)
from tests.support import wait_until

ROOT = Path(__file__).resolve().parents[1]
TOKEN = "fly-release-token"
PREVIOUS = "sha256:" + "1" * 64
BUILT = "sha256:" + "2" * 64
RELEASED = "9" * 40
CANDIDATE = "b" * 40
NEWER = "d" * 40
CORE_IMAGE = f"registry.fly.io/agentos-core@{PREVIOUS}"
# The fixtures pin the release plan; the plan tests call the real subprocess path.
REAL_CANDIDATE_GATE_SCOPE = CoreReleaser._candidate_gate_scope
REAL_RUN_PROTECTED = assurance_suite.run_protected
TREE = "c" * 40
SUITE_ID = "00000000-0000-4000-8000-000000000001"
SUITE_DIGEST = "sha256:" + "5" * 64
CASE = "tests.test_guard.GuardTest.test_injection_is_refused"


class FakeClock:
    def __init__(self):
        self.now = 1_000_000.0

    def monotonic(self):
        return self.now

    def time(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class FakeMachines:
    """The Machines API for the core app and the gate app, as the HTTP seam.

    Updating the core Machine moves its digest at once; its readiness check
    reports passing on every later observation unless the digest is marked
    unready. The gate app accepts watcher Machines and their metadata.
    """

    def __init__(self, clock, *, state="started"):
        self.clock = clock
        self.calls = []
        self.unready = set()
        self.refuse_update = False
        self.ignore_guest = False
        self.core = {
            "id": "e780", "state": state, "events": [],
            "config": {"image": "registry.fly.io/agentos-core:deployment-x",
                       "guest": {"cpu_kind": "performance", "cpus": 4, "memory_mb": 12288},
                       "env": {"A": "1"}, "mounts": [{"volume": "vol_core", "path": "/data"}]},
            "image_ref": {"registry": "registry.fly.io", "repository": "agentos-core",
                          "tag": "deployment-x", "digest": PREVIOUS},
            "checks": []}
        self.apps = {"agentos-core": {"e780": self.core}, "agentos-stage1-probe": {}}
        self.created = 0
        # The image smoke Machine exits at once with this code; None never exits.
        self.smoke_exit = 0
        self.smoke_configs = []
        # How many smoke creations the registry answers with MANIFEST_UNKNOWN
        # first, as Fly's registry did 1.2 s after the 2026-10-12 push.
        self.smoke_unresolvable = 0
        self.refuse_smoke = False
        # The digest the registry reports for the smoke Machine; None means
        # the one its configuration pins.
        self.smoke_resolved_digest = None
        self.refuse_watcher = False
        # Fly leaves an update stopped when the Machine was not started before it.
        self.leave_stopped = set()
        self.refuse_start = False

    def _stamp(self):
        return datetime.fromtimestamp(self.clock.time(), timezone.utc).isoformat()

    def __call__(self, method, url, body, headers):
        payload = json.loads(body) if body else None
        self.calls.append((method, url, payload, dict(headers)))
        assert headers.get("Authorization") == f"Bearer {TOKEN}", headers
        app, _, rest = url.removeprefix("https://api.machines.dev/v1/apps/").partition("/")
        machines = self.apps[app]
        if method == "POST" and rest == "machines":
            smoke = payload["config"]["init"] == {"cmd": core_release.SMOKE_CMD}
            if self.refuse_watcher and not smoke:
                return 422, json.dumps({"error": "refused"})
            if smoke and self.refuse_smoke:
                return 422, json.dumps({"error": "refused"})
            if smoke and self.smoke_unresolvable > 0:
                self.smoke_unresolvable -= 1
                image = payload["config"]["image"]
                return 400, json.dumps({"error": (
                    f"failed to get manifest {image}: request failed: not found [http 404]: "
                    '{"errors":[{"code":"MANIFEST_UNKNOWN","message":"manifest unknown"}]}')})
            self.created += 1
            machine = {"id": f"w{self.created}", "state": "started", "events": [],
                       "name": payload["name"], "config": payload["config"],
                       "image_ref": {"registry": "registry.fly.io", "repository": "agentos-core",
                                     "digest": payload["config"]["image"].split("@")[1]}}
            if smoke:
                if self.smoke_resolved_digest is not None:
                    machine["image_ref"]["digest"] = self.smoke_resolved_digest
                self.smoke_configs.append((machine["id"], payload))
                if self.smoke_exit is not None:
                    machine["state"] = "stopped"
                    machine["events"] = [{"type": "exit", "request": {
                        "exit_event": {"exit_code": self.smoke_exit}}}]
            machines[machine["id"]] = machine
            return 200, json.dumps(machine)
        match = re.fullmatch(r"machines/([^/?]+)(.*)", rest)
        machine = machines.get(match.group(1))
        if machine is None:
            return 404, json.dumps({"error": "not found"})
        tail = match.group(2)
        if method == "GET":
            if machine is self.core and machine["state"] == "started":
                digest = machine["image_ref"]["digest"]
                machine["checks"] = [{"name": "readiness",
                                      "status": "critical" if digest in self.unready else "passing",
                                      "updated_at": self._stamp()}]
            return 200, json.dumps(machine)
        if method == "POST" and tail == "":
            if self.refuse_update:
                return 422, json.dumps({"error": f"refused with {TOKEN}"})
            guest = machine["config"].get("guest")
            machine["config"] = payload["config"]
            if self.ignore_guest:
                machine["config"]["guest"] = guest
            machine["image_ref"]["digest"] = payload["config"]["image"].split("@")[1]
            machine["checks"] = []
            if machine["image_ref"]["digest"] in self.leave_stopped:
                machine["state"] = "stopped"
            return 200, json.dumps(machine)
        if method == "POST" and tail == "/start":
            if self.refuse_start:
                return 412, json.dumps({"error": f"start refused with {TOKEN}"})
            machine["state"] = "started"
            return 200, json.dumps({"previous_state": "stopped"})
        if method == "POST" and tail.startswith("/metadata/"):
            machine["config"].setdefault("metadata", {})[tail.split("/")[2]] = payload["value"]
            return 204, ""
        if method == "DELETE":
            machines.pop(machine["id"])
            return 200, json.dumps({"ok": True})
        raise AssertionError((method, url))

    def watcher(self):
        return next(iter(self.apps["agentos-stage1-probe"].values()), None)


class FakeFly:
    """Subprocesses the release runs: the candidate gate, fly, flyctl."""

    def __init__(self):
        self.calls = []
        self.gate_passes = True
        self.build_fails = False
        self.machines = 1
        self.plan = None  # the candidate's own ``--plan`` answer, when the real path runs

    def __call__(self, argv, **kwargs):
        argv = list(argv)
        if "--plan" in argv:
            self.calls.append(("plan", argv, kwargs))
            assert self.plan is not None, "the fixture pins the plan unless a test supplies one"
            return self.plan(argv)
        if "--verdict-path" in argv:
            self.calls.append(("gate", argv, kwargs))
            path = Path(argv[argv.index("--verdict-path") + 1])
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({
                "schema": "agentos.gate-verdict.v1", "passed": self.gate_passes,
                "complete": True, "fly_reconciliation_complete": True,
                "failed_modules": [] if self.gate_passes else ["test_alpha"],
                "wedged_modules": [], "failing_tests": [], "failures": [], "shard_status": []}))
            return subprocess.CompletedProcess(argv, 0 if self.gate_passes else 1)
        key = argv[1]
        self.calls.append((key, argv, kwargs))
        env = kwargs.get("env") or {}
        assert env.get("FLY_API_TOKEN") == TOKEN, (key, env.get("FLY_API_TOKEN"))
        if key == "machines":
            return subprocess.CompletedProcess(argv, 0, json.dumps([{
                "id": f"e78{index}", "state": "started",
                "config": {"image": "registry.fly.io/agentos-core:deployment-x",
                           "mounts": [{"volume": "vol_core", "path": "/data"}]},
                "image_ref": {"registry": "registry.fly.io", "repository": "agentos-core",
                              "tag": "deployment-x", "digest": PREVIOUS}}
                for index in range(self.machines)]), "")
        if key == "deploy":
            assert argv[0] == "flyctl" and "--build-only" in argv and "--push" in argv
            assert kwargs["env"]["HOME"].endswith("fly-home")
            context = Path(kwargs["cwd"])
            self.context_modes = {
                str(path.relative_to(context)): path.lstat().st_mode & 0o777
                for path in [context, *context.rglob("*")] if not path.is_symlink()}
            if self.build_fails:
                return subprocess.CompletedProcess(argv, 1, "", f"builder refused {TOKEN}")
            label = argv[argv.index("--image-label") + 1]
            return subprocess.CompletedProcess(
                argv, 0, f"==> Building image\nimage: registry.fly.io/agentos-core:{label}@{BUILT}\n", "")
        raise AssertionError(argv)

    def keys(self):
        return [key for key, *_ in self.calls]


class CoreReleaseTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(mock.patch("agentos.assurance_suite._git", side_effect=committed_assurance_git))
        # The protected copy's storage and contained run are stubbed here;
        # tests/test_assurance_suite.py runs them over real fixture commits.
        self.protected_status = "passed"
        self.protected = mock.Mock(side_effect=self._protected_verdict)
        self.enterContext(mock.patch("agentos.assurance_suite.run_protected", self.protected))
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name).resolve()
        self.state = root / "state"
        self.state.mkdir()
        self.repo = self.state / DEPLOY_CHECKOUT_NAME
        self.repo.mkdir()
        (self.repo / ".git").write_text("gitdir: elsewhere\n")
        self.source = self.state / "core-release-source"
        self.config = DeployConfig(self.repo, Path("/usr/bin/python3"), self.state)
        self.config.deployment_file.write_text(json.dumps({
            "schema": 1, "deployed_commit": RELEASED, "checkout": str(self.repo),
            "source_repository": str(self.source), "git_common_dir": str(self.source / ".git"),
            "remote": {"name": "origin", "url": "https://github.com/btmerr/agent-os-v1.git"},
            "fly_core": {"deployed_commit": RELEASED, "image_digest": PREVIOUS,
                         "image": CORE_IMAGE, "machine_id": "e780", "volume": "vol_core"}}))
        self.config.fly_api_token_file.write_text(TOKEN + "\n")
        self.stamp = root / "build-stamp.json"
        self.stamp.write_text(json.dumps({"commit": RELEASED, "tree": TREE}))
        self.enterContext(mock.patch.dict(os.environ, {
            REPOSITORY_VAR: "btmerr/agent-os-v1", FLY_GATE_APP_VAR: "agentos-stage1-probe",
            FLY_GATE_REGION_VAR: "lax", "AGENTOS_STATE_ROOT": str(self.state),
            "FLY_API_TOKEN": "ambient-token"}))
        for name in ("AGENTOS_FLY_GATE_REQUIRED", "AGENTOS_FLY_GATE_IMAGE",
                     "AGENTOS_POSTGRES_CONFIG", "AGENTOS_FLY_CHECK_IMAGE"):
            os.environ.pop(name, None)
        self.enterContext(mock.patch.dict(sys.modules, {"psycopg": None}))
        self.enterContext(mock.patch("agentos.deploy.os.getloadavg", return_value=(0.0, 0.0, 0.0)))
        # A Fly gate Machine's root filesystem is below the driver's 10 GiB
        # floor; the fixture's disk must not decide a deferral.
        self.enterContext(mock.patch(
            "agentos.deploy.shutil.disk_usage",
            return_value=shutil.disk_usage(self.state)._replace(free=100 * 1024 ** 3)))
        # The release plan is a subprocess in the candidate worktree; ordinary
        # fixtures supply the plan. The plan tests restore the real method.
        self.enterContext(mock.patch.object(CoreReleaser, "_candidate_gate_scope",
                                            return_value={"kind": "focused", "reason": "fixture",
                                                          "base_commit": RELEASED, "modules": []}))
        self.enterContext(mock.patch("agentos.release_checks.environment_identity",
                                    return_value="test-environment"))
        self.clock = FakeClock()
        self.enterContext(mock.patch("agentos.core_release.time.time", self.clock.time))
        # The core never drains pipelines; it waits only on in-flight
        # deliveries, read from these answers.
        self.enterContext(mock.patch(
            "agentos.deploy.await_verifying_reviewing_drain",
            mock.Mock(side_effect=AssertionError("the core never drains pipelines"))))
        self.deliveries = []
        self.delivery_reads = []
        self.enterContext(mock.patch("agentos.storage.deploy_state.selected", lambda: True))
        self.enterContext(mock.patch("agentos.storage.deploy_state.delivering", self._delivering))
        self.work = []
        self.enterContext(mock.patch("agentos.storage.deploy_state.busy", lambda root: list(self.work)))
        # The fixture core has no database: its schema step has nothing to apply.
        self.enterContext(mock.patch.object(CoreReleaser, "migrate_candidate_schema", return_value=None))
        self.proof_line = json.dumps({"schema": "agentos.serve-startup-proof.<redacted>",
                                      "listening": True, "port": 39517})
        self.proof_process = mock.Mock(pid=98765, returncode=0)
        self.proof_process.communicate.return_value = (self.proof_line + "\n", None)
        self.proof_spawn = mock.Mock(return_value=self.proof_process)
        self.enable()

    def enable(self, value=True):
        (self.state / "policy.json").write_text(json.dumps({POLICY_KEY: value}))

    def _protected_verdict(self, repo, candidate, **kwargs):
        """The protected copy's verdict, from the real evidence builder."""
        status = self.protected_status
        rows = [{"class": "prompt_injection", "kind": "attack", "test": CASE, "expected": "caught",
                 "outcome": "caught" if status == "passed" else "regressed"}]
        report = assurance_suite.evidence(rows, {}, floor={"prompt_injection": 1},
                                          scenario_paths={CASE: ["engine:claude"]})
        record = {"status": status, "suite_id": SUITE_ID, "digest": SUITE_DIGEST, "candidate_commit": candidate,
                  **({"error": "assurance_protected.revoked"} if status == "unavailable" else {})}
        return {**report, "ok": status == "passed", "protected": record}

    def _delivering(self, root, now, window):
        # The release is published before this last check (await_core_release).
        self.delivery_reads.append((window, self.pending() is not None))
        return self.deliveries.pop(0) if self.deliveries else []

    def attestation(self):
        return json.loads(self.config.deployment_file.read_text())

    def releaser(self, *, candidate=CANDIDATE, planning_jobs=0):
        """A driver over the fakes with the checkout already attested."""
        self.fly, self.machines = FakeFly(), FakeMachines(self.clock)
        deployer = CoreReleaser(self.config, http=self.machines, build_stamp_path=self.stamp,
                                run=self.fly, popen=self.proof_spawn, sleep=self.clock.sleep,
                                monotonic=self.clock.monotonic)
        deployer.status_stream = io.StringIO()  # waiting lines stay out of the test output
        self.git_calls = []

        def git(*args, cwd=None, check=True):
            self.git_calls.append(args)
            if args[:3] == ("worktree", "add", "--quiet"):
                stage = Path(args[-2])
                stage.mkdir(parents=True)
                shutil.copy(ROOT / FLY_CORE_CONFIG, stage / FLY_CORE_CONFIG)
                # What a checkout under the core's umask 0077 looks like.
                package = stage / "agentos"
                package.mkdir(mode=0o700)
                (package / "core_supervisor.py").write_text("")
                (package / "core_supervisor.py").chmod(0o600)
                (stage / "entrypoint.sh").write_text("")
                (stage / "entrypoint.sh").chmod(0o700)
                (stage / "link").symlink_to("entrypoint.sh")
            elif args[:3] == ("worktree", "remove", "--force"):
                shutil.rmtree(args[-1], ignore_errors=True)
            return subprocess.CompletedProcess([], 0, "", "")

        def output(*args, cwd=None):
            if args[0] == "status":
                return ""
            if args[0] == "show":
                return TREE
            if args[0] == "rev-parse" and args[-1] == "HEAD" and self.head is not None and cwd is None:
                return self.head  # the deploy checkout; a worktree answers its candidate
            return candidate

        self.head = None
        deployer.git = mock.Mock(side_effect=git)
        deployer._output = mock.Mock(side_effect=output)
        deployer.validate_checkout = lambda: RELEASED
        deployer.fetch_candidate = lambda: candidate
        deployer.active_planning_jobs = lambda: planning_jobs
        deployer._bootstrap = mock.Mock()
        deployer.record_deploy_receipts = mock.Mock(return_value={"recorded": [], "skipped": []})
        deployer.sync_remote_checkouts = mock.Mock(return_value=[])
        return deployer

    def pending(self):
        path = self.state / PENDING_NAME
        return json.loads(path.read_text()) if path.exists() else None

    def assert_token_confined(self, *outcomes):
        """The file token reaches fly children's environments and the API
        header only: never an argv, a persisted file, or a result."""
        for key, argv, kwargs in self.fly.calls:
            self.assertNotIn(TOKEN, json.dumps(argv))
        persisted = [self.config.deployment_file, *self.state.glob("fly-core-*.json"),
                     *self.state.glob("verification-evidence/deploy/*.release.json")]
        for text in [*(path.read_text() for path in persisted), *map(str, outcomes)]:
            self.assertNotIn(TOKEN, text)
            self.assertNotIn("ambient-token", text)

    # -- policy gate and configuration ------------------------------------

    def test_disabled_key_skips_before_touching_anything(self):
        self.enable(False)
        deployer = self.releaser()
        self.assertEqual(deployer.observe(),
                         {"status": "skipped", "reason": "core_auto_release_disabled"})
        self.assertEqual((self.fly.calls, self.machines.calls, self.git_calls), ([], [], []))
        deployer._bootstrap.assert_not_called()

    def test_missing_repository_or_watcher_configuration_skips(self):
        deployer = self.releaser()
        with mock.patch.dict(os.environ, {REPOSITORY_VAR: "../evil"}):
            self.assertEqual(deployer.observe()["reason"], "release_repository_unconfigured")
        with mock.patch.dict(os.environ, {FLY_GATE_APP_VAR: ""}):
            self.assertEqual(deployer.observe()["reason"], "release_watcher_app_unconfigured")
        self.assertEqual(self.fly.calls, [])

    def test_deploy_tick_reports_the_disabled_key_without_a_driver(self):
        from agentos import core_supervisor
        self.enable(False)
        plan = {"state_root": str(self.state),
                "paths": {"deploy_checkout": str(self.repo), "control": str(self.state / "core")}}
        output = io.StringIO()
        with mock.patch("agentos.core_release.CoreReleaser") as driver:
            with mock.patch("sys.stdout", output):
                core_supervisor.deploy_tick(plan)
        driver.assert_not_called()
        self.assertEqual(json.loads(output.getvalue()),
                         {"status": "skipped", "reason": "core_auto_release_disabled"})

    def test_deploy_tick_defers_when_another_transaction_owns_the_lock(self):
        from agentos import core_supervisor
        from agentos.deploy import DeployError
        self.enable(True)
        plan = {"state_root": str(self.state),
                "paths": {"deploy_checkout": str(self.repo), "control": str(self.state / "core")}}
        output = io.StringIO()
        busy = DeployError("another continuous-deploy transaction owns the deploy lock")
        with mock.patch("agentos.deploy.deployment_transaction", side_effect=busy), \
                mock.patch("agentos.core_release.CoreReleaser") as driver, \
                mock.patch("sys.stdout", output):
            core_supervisor.deploy_tick(plan)
        driver.assert_not_called()
        self.assertEqual(json.loads(output.getvalue())["reason"], "deploy_lock_busy")

    # -- release batching -----------------------------------------------------

    def _released_at(self, proved_at):
        data = self.attestation()
        data["fly_core"]["proved_at"] = proved_at
        self.config.deployment_file.write_text(json.dumps(data))

    def test_new_commit_inside_the_release_interval_waits_for_the_window(self):
        self._released_at(self.clock.now - 600)
        deployer = self.releaser()
        result = deployer.observe()
        self.assertEqual((result["status"], result["reason"], result["commit"]),
                         ("deferred", "release_interval", CANDIDATE))
        self.assertEqual((result["interval_seconds"], result["retry_after_seconds"],
                          result["released_at"], result["retry"]),
                         (1800, 1200, self.clock.now - 600, "interval_elapsed"))
        self.assertEqual((self.fly.calls, self.machines.calls), ([], []))
        self.assertIsNone(self.pending())

    def test_release_interval_elapsed_zero_or_unknown_releases_at_once(self):
        deployer = self.releaser()
        self.assertIsNone(deployer._release_interval_deferral(
            CANDIDATE, {"proved_at": self.clock.now - 1800}))
        self.assertIsNone(deployer._release_interval_deferral(CANDIDATE, {}))
        (self.state / "policy.json").write_text(json.dumps({POLICY_KEY: True, INTERVAL_KEY: 0}))
        self.assertIsNone(deployer._release_interval_deferral(
            CANDIDATE, {"proved_at": self.clock.now - 1}))

    # -- a green new commit --------------------------------------------------

    def check_image_releaser(self):
        """Disposable committed verifier sources; exec hosts already match."""
        deployer = self.releaser()
        old_commit = "0123456789ab"
        for commit in (old_commit, CANDIDATE):
            for relative in CHECK_CELL_MODULES:
                path = self.repo / "image-sources" / commit / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("# verifier\n" + ("# newer\n" if commit == CANDIDATE else ""))

        def source_at(commit, relative):
            root = self.repo / "image-sources" / commit
            if not root.is_dir():
                raise LookupError(commit)
            path = root / relative
            return path.read_text() if path.is_file() else None

        deployer._source_at = mock.Mock(side_effect=source_at)
        image = lambda commit: f"registry.fly.io/agentos-exec:worker-{commit}@sha256:" + "a" * 64
        os.environ["AGENTOS_FLY_CHECK_IMAGE"] = image(old_commit)
        host = mock.Mock(kind="fly")
        host.fly.image = image(CANDIDATE)
        self.enterContext(mock.patch("agentos.runner.remote.load_hosts", return_value=[host]))
        return deployer, image

    def test_stale_check_image_defers_before_assurance_and_retries_after_pin_correction(self):
        deployer, image = self.check_image_releaser()
        before = self.config.deployment_file.read_bytes()
        result = deployer.observe()
        self.assertEqual((result["status"], result["reason"], result["commit"], result["retry"]),
                         ("deferred", "check_image_stale", CANDIDATE, "next_tick"))
        self.assertIn("worker-0123456789ab", result["detail"])
        for relative in CHECK_CELL_MODULES:
            self.assertIn(relative, result["detail"])
        self.protected.assert_not_called()
        self.assertEqual((self.fly.calls, self.machines.calls), ([], []))
        self.assertEqual(self.config.deployment_file.read_bytes(), before)
        self.assertIsNone(self.pending())
        # A later tick with the same candidate resumes, without a failed-candidate park.
        os.environ["AGENTOS_FLY_CHECK_IMAGE"] = image(CANDIDATE)
        self.assertEqual(deployer.observe()["status"], "releasing")
        self.protected.assert_called_once()
        self.assertEqual(self.pending()["candidate"], CANDIDATE)

    def test_matching_check_image_releases(self):
        deployer, image = self.check_image_releaser()
        os.environ["AGENTOS_FLY_CHECK_IMAGE"] = image(CANDIDATE)
        self.assertEqual(deployer.observe()["status"], "releasing")
        self.protected.assert_called_once()

    def test_untagged_bootstrap_check_image_defers_as_stale(self):
        # An untagged pin cannot show its verifier matches (2026-11-27 outage).
        deployer, _ = self.check_image_releaser()
        os.environ["AGENTOS_FLY_CHECK_IMAGE"] = "registry.fly.io/agentos-exec:bootstrap@sha256:" + "a" * 64
        observed = deployer.observe()
        self.assertEqual((observed["status"], observed["reason"]), ("deferred", "check_image_stale"))

    def test_enabled_refresh_keeps_its_path_despite_a_stale_check_image(self):
        deployer, _ = self.check_image_releaser()
        (self.state / "policy.json").write_text(json.dumps({
            POLICY_KEY: True, "deploy.core_release_worker_images": True}))
        waiting = {"status": "deferred", "reason": "worker_images_pending", "commit": CANDIDATE}
        with mock.patch("agentos.worker_release.refresh", return_value=waiting) as refresh:
            self.assertEqual(deployer.observe()["reason"], waiting["reason"])
        self.protected.assert_called_once()
        refresh.assert_called_once()
        self.assertEqual(refresh.call_args.kwargs["candidate"], CANDIDATE)
        self.assertNotIn("deploy", self.fly.keys(), "refresh still holds the core build")

    def test_floor_check_uses_deployed_core_commit_and_defers_before_gate(self):
        deployer = self.releaser()
        deployer.validate_checkout = lambda: "a" * 40
        before = self.config.deployment_file.read_bytes()
        floors = {RELEASED: {"attack": 3, "removed": 1}, CANDIDATE: {"attack": 2}}
        with mock.patch("agentos.assurance_suite._git", side_effect=lambda root, *args:
                        committed_assurance_git(root, *args, floors=floors)):
            result = deployer.observe()
        self.assertEqual((result["status"], result["reason"]), ("deferred", "assurance_floor_lowered"))
        self.assertEqual(result["floor_drops"], ["attack", "removed"])
        self.assertEqual(result["assurance"]["baseline"]["commit"], RELEASED)
        self.assertEqual(self.fly.calls, [])
        self.assertEqual(self.machines.calls, [])
        self.assertEqual(self.config.deployment_file.read_bytes(), before)
        self.assertIsNone(self.pending())
        self.protected.assert_not_called()

    def test_release_assurance_is_the_protected_verdict_on_the_exact_candidate(self):
        deployer = self.releaser()
        self.assertEqual(deployer.observe()["status"], "releasing")
        self.protected.assert_called_once_with(self.repo, CANDIDATE, state_root=self.state,
                                               work_root=self.state, reuse=None)
        assurance = self.pending()["gate"]["assurance"]
        self.assertTrue(assurance["ok"])
        self.assertEqual(assurance["baseline"]["commit"], RELEASED)
        protected = assurance["protected"]
        self.assertEqual((protected["protected"]["digest"], protected["protected"]["candidate_commit"]),
                         (SUITE_DIGEST, CANDIDATE))
        self.assertEqual(set(protected["coverage"]), set(protected["floor"]))
        self.assertEqual(protected["coverage"]["prompt_injection"]["exercised"], ["engine:claude"])
        cached = self.state / "verification-evidence" / "assurance" / f"{CANDIDATE}.json"
        self.assertEqual(json.loads(cached.read_text()), protected)

    def test_the_protected_check_holds_the_tip_only_while_it_runs(self):
        seen = []
        verdict = self.protected.side_effect

        def observed(repo, candidate, **kwargs):
            seen.append(self.attestation().get(ASSURANCE_HOLD_KEY))
            return verdict(repo, candidate, **kwargs)
        self.protected.side_effect = observed
        started = self.clock.time()
        self.assertEqual(self.releaser().observe()["status"], "releasing")
        self.assertEqual(seen, [{"commit": CANDIDATE, "since": started}])
        self.assertNotIn(ASSURANCE_HOLD_KEY, self.attestation())

        (self.state / PENDING_NAME).unlink()
        self.protected.side_effect = RuntimeError("cell lost")
        with self.assertRaises(RuntimeError):
            self.releaser().observe()
        self.assertNotIn(ASSURANCE_HOLD_KEY, self.attestation(), "a crashed check clears its hold")

    def test_a_fresh_protected_check_prints_what_it_waits_for_until_it_ends(self):
        # 2026-11-19: the check ran 29 minutes and the driver printed nothing.
        stream, verdict = io.StringIO(), self.protected.side_effect

        def lines():
            return [json.loads(line) for line in stream.getvalue().splitlines()]

        def slow(repo, candidate, **kwargs):
            wait_until(lambda: len(lines()) >= 3, describe="three waiting status lines")
            return verdict(repo, candidate, **kwargs)
        self.protected.side_effect = slow
        deployer = self.releaser()
        deployer.status_stream = stream
        with mock.patch.object(core_release, "WAIT_REPORT_SECONDS", 0.01):
            self.assertEqual(deployer.observe()["status"], "releasing")
        printed = lines()
        self.assertGreaterEqual(len(printed), 3)
        self.assertEqual({(row["status"], row["reason"], row["commit"]) for row in printed},
                         {("waiting", "assurance_protected_running", CANDIDATE)})
        self.assertTrue(all(isinstance(row["elapsed_seconds"], int) for row in printed))
        self.assertNotIn("release-wait-report", [thread.name for thread in threading.enumerate()])
        self.assertEqual(lines(), printed, "nothing prints after the check ends")

        # The cached verdict is reused at once: no line says a check is running.
        (self.state / PENDING_NAME).unlink()
        self.protected.side_effect = verdict
        deployer = self.releaser()
        deployer.status_stream = quiet = io.StringIO()
        self.assertEqual(deployer.observe()["status"], "releasing")
        self.assertEqual(quiet.getvalue(), "")

    # -- one release, one commit ---------------------------------------------

    def unpin(self):
        """The pinned commit gave way, as when it leaves main or outlives the cap."""
        self.releaser()._clear_release_pin()

    def pinned(self):
        """A release held by running work after its protected check passed."""
        deployer = self.releaser()
        self.work = ["job-1"]
        self.assertEqual(deployer.observe()["reason"], "work_active")
        self.assertEqual(self.attestation()[core_release.RELEASE_PIN_KEY],
                         {"commit": CANDIDATE, "since": self.clock.time()})
        return deployer

    def test_a_merge_after_the_protected_check_waits_for_the_next_release(self):
        # 2026-11-09: each merge moved the tip of main, each tick ran the
        # eleven-minute check again on the new tip, and no release finished.
        deployer = self.pinned()
        deployer.fetch_candidate = lambda: NEWER
        self.clock.now += 600
        self.work = []
        self.assertEqual(deployer.observe()["status"], "releasing")
        self.assertEqual(self.pending()["candidate"], CANDIDATE)
        self.assertEqual([call.args[1] for call in self.protected.call_args_list], [CANDIDATE] * 2)
        self.assertIsNotNone(self.protected.call_args.kwargs["reuse"], "the passed verdict stands")
        self.assertIn(("merge-base", "--is-ancestor", CANDIDATE, NEWER), self.git_calls)

    def test_a_pin_that_can_no_longer_release_gives_way_to_the_tip(self):
        deployer = self.pinned()
        on_main = deployer.git

        def expire():
            self.clock.now += core_release.IDLE_HOLD_MAX_SECONDS

        def leave_main():
            deployer.git = lambda *args, cwd=None, check=True: subprocess.CompletedProcess(
                [], int(args[-1] == NEWER), "", "")

        def edit(change):
            data = self.attestation()
            change(data)
            self.config.deployment_file.write_text(json.dumps(data))
        for reason, change in (
                ("older than the hold cap", expire), ("no longer on main", leave_main),
                ("already live", lambda: edit(lambda data: data["fly_core"].update(deployed_commit=CANDIDATE))),
                ("the tip is live", lambda: edit(lambda data: data["fly_core"].update(deployed_commit=NEWER))),
                ("malformed", lambda: edit(lambda data: data.update(
                    {core_release.RELEASE_PIN_KEY: {"commit": "main", "since": self.clock.time()}})))):
            with self.subTest(reason):
                deployer._pin_release(CANDIDATE)
                self.assertEqual(deployer._release_candidate(NEWER), CANDIDATE)
                change()
                self.assertEqual(deployer._release_candidate(NEWER), NEWER)
                self.assertNotIn(core_release.RELEASE_PIN_KEY, self.attestation())
                deployer.git = on_main
                edit(lambda data: data["fly_core"].update(deployed_commit=RELEASED))
        self.assertIn(("merge-base", "--is-ancestor", RELEASED, CANDIDATE), self.git_calls)

    def test_a_parked_candidate_drops_its_pin(self):
        deployer = self.pinned()
        self.work = []
        self.fly.gate_passes = False
        with self.assertRaisesRegex(DeployError, "candidate gate exited 1"):
            deployer.observe()
        self.assertNotIn(core_release.RELEASE_PIN_KEY, self.attestation())
        parked = deployer.observe()
        self.assertEqual((parked["reason"], parked["retry"]), ("candidate_gate_failed", "new_commit"))
        self.assertNotIn(core_release.RELEASE_PIN_KEY, self.attestation())

    def test_a_release_waits_for_a_merge_between_its_gate_and_its_push(self):
        # PR 1917 (2026-11-22): the gate lock was free between the merge gate
        # and the push, and the release restarted the core in that gap.
        from agentos import deploy
        merge = os.open(self.state / deploy.MERGE_HANDOFF_LOCK_NAME, os.O_CREAT | os.O_RDWR, 0o600)
        self.addCleanup(os.close, merge)
        fcntl.flock(merge, fcntl.LOCK_SH)
        with mock.patch.object(core_release, "MERGE_GATE_RELEASE_WAIT_SECONDS", 0.02), \
                mock.patch("agentos.deploy.GATE_LOCK_POLL_SECONDS", 0.01):
            result = self.releaser().observe()
        result.pop("deployment_timing", None)
        self.assertEqual(result, {"status": "deferred", "reason": "merge_gate_running", "commit": CANDIDATE})
        self.assertIsNone(self.machines.watcher(), "never handed off under a merge in flight")
        gate = os.open(self.state / "candidate-gate.lock", os.O_CREAT | os.O_RDWR, 0o600)
        self.addCleanup(os.close, gate)
        fcntl.flock(gate, fcntl.LOCK_EX | fcntl.LOCK_NB)  # the deferral released the gate lock
        fcntl.flock(gate, fcntl.LOCK_UN)

    def test_a_release_waits_its_turn_behind_a_running_merge_gate(self):
        # 2026-11-09: the release refused at once when a merge gate held the
        # lock, three ticks in a row, each after a full protected check.
        gate = os.open(self.state / "candidate-gate.lock", os.O_CREAT | os.O_RDWR, 0o600)
        self.addCleanup(os.close, gate)
        fcntl.flock(gate, fcntl.LOCK_EX)
        with mock.patch.object(core_release, "MERGE_GATE_RELEASE_WAIT_SECONDS", 0.02), \
                mock.patch("agentos.deploy.GATE_LOCK_POLL_SECONDS", 0.01):
            result = self.releaser().observe()
        result.pop("deployment_timing", None)
        self.assertEqual(result, {"status": "deferred", "reason": "merge_gate_running", "commit": CANDIDATE})
        self.assertEqual(self.fly.keys(), [])
        self.assertEqual(self.attestation()[core_release.RELEASE_PIN_KEY]["commit"], CANDIDATE,
                         "the next tick resumes this commit without a second check")

        polls = []

        def gate_finishes(seconds):
            polls.append(seconds)
            fcntl.flock(gate, fcntl.LOCK_UN)
        with mock.patch("agentos.deploy.time.sleep", gate_finishes):
            self.assertEqual(self.releaser().observe()["status"], "releasing")
        self.assertTrue(polls, "the release polled for the lock")
        self.assertIsNotNone(self.protected.call_args.kwargs["reuse"])

    def enforced(self):
        return self.state / "verification-evidence" / "assurance" / PROTECTED_ENFORCED_NAME

    def test_before_the_first_pass_a_protected_verdict_is_recorded_but_does_not_hold(self):
        for status in ("failed", "unavailable"):
            with self.subTest(status):
                self.protected_status = status
                deployer = self.releaser()
                self.assertEqual(deployer.observe()["status"], "releasing")
                assurance = self.pending()["gate"]["assurance"]
                self.assertEqual((assurance["ok"], assurance["protected_advisory"]), (False, True))
                self.assertEqual(assurance["protected"]["protected"]["status"], status)
                self.assertFalse(self.enforced().exists())
                deployer.pending_file.unlink()

    def test_the_first_passed_protected_verdict_turns_enforcement_on_for_good(self):
        deployer = self.releaser()
        self.assertEqual(deployer.observe()["status"], "releasing")
        self.assertNotIn("protected_advisory", self.pending()["gate"]["assurance"])
        self.assertEqual(json.loads(self.enforced().read_text())["candidate_commit"], CANDIDATE)
        deployer.pending_file.unlink()
        self.protected_status = "unavailable"
        result = self.releaser().observe()
        self.assertEqual((result["status"], result["reason"]), ("deferred", "assurance_protected_unavailable"))
        self.assertIsNone(self.pending())

    def test_a_failing_or_unavailable_protected_verdict_holds_the_release_before_the_gate(self):
        self.enforced().parent.mkdir(parents=True)
        self.enforced().write_text("{}")
        for status, reason, retry in (("failed", "assurance_protected_failed", "new_commit"),
                                      ("unavailable", "assurance_protected_unavailable", "protected_assurance")):
            with self.subTest(status):
                self.protected_status = status
                deployer = self.releaser()
                result = deployer.observe()
                self.assertEqual((result["status"], result["reason"], result["retry"]), ("deferred", reason, retry))
                self.assertEqual((result["protected"]["digest"], result["protected"]["candidate_commit"]),
                                 (SUITE_DIGEST, CANDIDATE))
                self.assertFalse(result["assurance"]["ok"])
                self.assertEqual(result["assurance"]["baseline"]["floor_drops"], [])
                self.assertEqual((self.fly.calls, self.machines.calls), ([], []))
                self.assertIsNone(self.pending())
        cached = json.loads((self.state / "verification-evidence" / "assurance" / f"{CANDIDATE}.json").read_text())
        self.assertEqual(cached["protected"]["status"], "failed", "an unavailable verdict is never kept")
        self.releaser().observe()
        self.assertEqual(self.protected.call_args.kwargs["reuse"], cached)

    def test_real_protected_execution_without_an_owner_binding_fails_closed(self):
        self.enforced().parent.mkdir(parents=True)
        self.enforced().write_text("{}")
        with mock.patch("agentos.assurance_suite.run_protected", REAL_RUN_PROTECTED):
            result = self.releaser().observe()
        self.assertEqual((result["status"], result["reason"]), ("deferred", "assurance_protected_unavailable"))
        self.assertEqual(result["protected"]["error"], "assurance_protected.missing")
        self.assertEqual(result["protected"]["candidate_commit"], CANDIDATE)
        self.assertEqual(self.fly.calls, [])

    def test_floor_evidence_survives_hand_off_and_finalization(self):
        deployer = self.releaser()
        deployer.validate_checkout = lambda: "a" * 40
        self.assertEqual(deployer.observe()["status"], "releasing")
        gate = self.pending()["gate"]
        assurance = gate["assurance"]
        self.assertEqual(assurance["schema"], "agentos.assurance-suite.v2")
        self.assertEqual(assurance["baseline"]["commit"], RELEASED)
        self.assertTrue(assurance["ok"])
        self.pending_release(deployer, verdict={"outcome": "healthy"}, core_digest=BUILT,
                             stamp_commit=CANDIDATE, gate=gate)
        result = deployer.observe()
        self.assertEqual(result["status"], "deployed")
        self.assertEqual(result["gate"]["assurance"], assurance)
        evidence = json.loads(Path(result["evidence"]).read_text())
        self.assertEqual(evidence["gate"]["assurance"], assurance)
        self.assertEqual(Path(result["evidence"]),
                         self.state / "verification-evidence" / "deploy" / f"{CANDIDATE}.release.json")

    def test_green_commit_builds_the_image_and_hands_the_update_to_a_watcher(self):
        deployer = self.releaser()
        result = deployer.observe()
        self.assertEqual(
            {key: result[key] for key in ("status", "target", "commit", "image_digest",
                                          "machine_id", "watcher_app")},
            {"status": "releasing", "target": "fly-core", "commit": CANDIDATE,
             "image_digest": BUILT, "machine_id": "e780", "watcher_app": "agentos-stage1-probe"})
        self.assertEqual(self.fly.keys(), ["gate", "machines", "deploy"])
        build = self.fly.calls[2][1]
        self.assertEqual(build[:6], ["flyctl", "deploy", "--app", "agentos-core",
                                     "--config", FLY_CORE_CONFIG])
        self.assertIn(f"AGENTOS_BUILD_COMMIT={CANDIDATE}", build)
        self.assertIn(f"AGENTOS_BUILD_TREE={TREE}", build)
        self.assertEqual(build[build.index("--image-label") + 1], f"deploy-{CANDIDATE[:12]}")
        self.assertTrue(str(self.fly.calls[2][2]["cwd"]).startswith(
            str(self.state / "deploy-candidates")))
        # The gate ran before any build, and one delivery read preceded the
        # hand-off.
        self.assertEqual(self.delivery_reads, [(DELIVERY_INTENT_WINDOW_SECONDS, True)])
        watcher = self.machines.watcher()
        self.assertEqual(result["watcher_machine_id"], watcher["id"])
        config = watcher["config"]
        self.assertEqual(config["image"], CORE_IMAGE, "the watcher runs the deployed image")
        self.assertEqual(config["init"], {"entrypoint": ["python3"],
                                          "cmd": ["-m", "agentos.core_release", "watch"]})
        self.assertEqual(config["env"]["FLY_API_TOKEN"], TOKEN)
        self.assertEqual(json.loads(config["env"][INSTRUCTION_VAR]), {
            "app": "agentos-core", "machine_id": "e780", "candidate": CANDIDATE,
            "image": f"registry.fly.io/agentos-core@{BUILT}", "image_digest": BUILT,
            "previous_digest": PREVIOUS, "timeout_seconds": 900.0,
            "applied_schema_versions": [],
            "guest": {"cpu_kind": "performance", "cpus": 8, "memory_mb": 16384}})
        self.assertEqual((config["restart"], config["auto_destroy"]), ({"policy": "no"}, False))
        # The core Machine itself is untouched until the watcher acts.
        self.assertEqual(self.machines.core["image_ref"]["digest"], PREVIOUS)
        pending = self.pending()
        self.assertEqual(pending["applied_schema_versions"], [])
        self.assertEqual((pending["candidate"], pending["image_digest"], pending["previous_digest"],
                          pending["previous_commit"], pending["watcher_machine_id"]),
                         (CANDIDATE, BUILT, PREVIOUS, RELEASED, watcher["id"]))
        rollback = json.loads((self.state / "fly-core-rollback-config.json").read_text())
        self.assertEqual(rollback["image"], CORE_IMAGE)
        self.assertEqual(self.attestation()["fly_core"]["deployed_commit"], RELEASED,
                         "nothing is recorded before the watcher's verdict")
        self.assert_token_confined(result)
        self.assertFalse(list(self.state.glob("deploy-candidates/*")), "stage reclaimed")
        # The build context carries git's modes, not the core's umask 0077.
        self.assertEqual(
            {path: mode for path, mode in self.fly.context_modes.items()
             if path in (".", "agentos", "agentos/core_supervisor.py", "entrypoint.sh")},
            {".": 0o755, "agentos": 0o755, "agentos/core_supervisor.py": 0o644,
             "entrypoint.sh": 0o755})
        # The built image ran once, through its own entrypoint, before the hand-off.
        [(smoke_id, smoke)] = self.machines.smoke_configs
        self.assertEqual(smoke["config"]["image"], f"registry.fly.io/agentos-core@{BUILT}")
        self.assertEqual(smoke["config"]["init"], {"cmd": core_release.SMOKE_CMD},
                         "no entrypoint override: the privilege drop is part of the check")
        self.assertEqual(smoke["region"], "lax")
        self.assertNotIn(smoke_id, self.machines.apps["agentos-stage1-probe"], "smoke destroyed")
        self.assertEqual((smoke_id, watcher["id"]), ("w1", "w2"), "smoke before the watcher")
        self.assertNotIn(TOKEN, json.dumps(smoke))

    def test_pending_release_with_a_running_watcher_reports_releasing(self):
        deployer = self.releaser()
        first = deployer.observe()
        self.fly.calls.clear()
        again = deployer.observe()
        self.assertEqual(again["status"], "releasing")
        self.assertEqual((again["commit"], again["watcher_state"]), (CANDIDATE, "started"))
        self.assertEqual(self.fly.calls, [], "no second gate or build while one is in flight")
        self.assertEqual(again["watcher_machine_id"], first["watcher_machine_id"])

    # -- parks and deferrals never build -------------------------------------

    def test_declare_first_park_blocks_the_release_until_a_new_commit(self):
        deployer = self.releaser()
        with mock.patch.object(CoreReleaser, "_candidate_gate_scope", return_value={
                "kind": "blocked", "reason": "focused_test_modules is unknown",
                "base_commit": RELEASED, "paths": ["agentos/new_module.py"]}):
            with self.assertRaisesRegex(DeployError, "required release proof missing"):
                deployer.observe()
        self.assertEqual(self.fly.keys(), [])
        parked = deployer.observe()
        self.assertEqual((parked["status"], parked["reason"], parked["retry"]),
                         ("deferred", "candidate_gate_failed", "new_commit"))
        self.assertIn("focused_test_modules is unknown", parked["detail"])
        self.assertEqual((self.fly.keys(), self.machines.watcher(), self.pending()), ([], None, None))

    # -- the release plan is the candidate's own (2026-10-12 declaration gap) --

    def planning_releaser(self, plan):
        """A releaser whose candidate's ``tools/release_gate.py --plan``
        answers ``plan`` (dict, or a CompletedProcess factory)."""
        deployer = self.releaser()
        deployer._candidate_gate_scope = REAL_CANDIDATE_GATE_SCOPE.__get__(deployer)
        self.fly.plan = plan if callable(plan) else (
            lambda argv: subprocess.CompletedProcess(argv, 0, json.dumps({
                "schema": "agentos.release-plan.v1", "commit": CANDIDATE, "declarations_commit": CANDIDATE,
                "base_commit": argv[argv.index("--base") + 1], "scope": plan}) + "\n", ""))
        return deployer

    def test_release_plan_runs_in_the_candidate_and_its_declarations_judge_it(self):
        """2eed482c declared proof for a new iOS fixture; the core's running
        declarations did not know it and blocked the release. The plan now
        runs inside the candidate worktree on the core too."""
        scope = {"kind": "focused", "reason": "declared_behavior_checks", "base_commit": RELEASED,
                 "modules": ["test_ios_decisions", "test_structure_ratchet"]}
        deployer = self.planning_releaser(scope)
        result = deployer.observe()
        self.assertEqual((result["status"], result["commit"]), ("releasing", CANDIDATE))
        self.assertEqual(self.fly.keys(), ["plan", "gate", "machines", "deploy"])
        _, plan_argv, plan_kwargs = self.fly.calls[0]
        # The fixture's rev-parse answers the candidate for every checkout, so
        # the bound base is whatever the deploy checkout reported, not pinned here.
        self.assertEqual(plan_argv[2:5], ["tools/release_gate.py", "--plan", "--base"])
        self.assertEqual(len(plan_argv), 6)
        self.assertEqual(plan_kwargs["cwd"], self.fly.calls[1][2]["cwd"],
                         "the plan and the gate run in the same candidate worktree")
        self.assertNotIn("FLY_API_TOKEN", plan_kwargs["env"], "no token reaches the plan")
        self.assertEqual(self.fly.calls[1][1][3:7], ["--gate-module", "test_ios_decisions",
                                                     "--gate-module", "test_structure_ratchet"])
        expected = {**scope, "declarations_commit": CANDIDATE}
        self.assertEqual(self.pending()["gate"]["gate_scope"], expected)
        receipt = json.loads((self.state / "verification-evidence" / "deploy" / f"{CANDIDATE}.json").read_text())
        self.assertEqual(receipt["result"]["gate_scope"], expected,
                         "the gate receipt names whose declarations judged the candidate")
        self.assert_token_confined(result)

    def test_release_evidence_carries_the_judging_commit(self):
        deployer = self.releaser()
        verdict = {"outcome": "healthy", "image_digest": BUILT, "rollback": {"taken": False},
                   "issued_at": 1.0, "healthy_at": 2.0, "checks": []}
        self.pending_release(deployer, verdict=verdict, core_digest=BUILT, stamp_commit=CANDIDATE)
        pending = self.pending()
        pending["gate"] = {"passed": True, "gate_scope": {
            "kind": "focused", "modules": ["test_a"], "declarations_commit": CANDIDATE}}
        (self.state / PENDING_NAME).write_text(json.dumps(pending))
        self.assertEqual(deployer.observe()["status"], "deployed")
        evidence = json.loads((self.state / "verification-evidence" / "deploy"
                               / f"{CANDIDATE}.release.json").read_text())
        self.assertEqual(evidence["gate"]["gate_scope"]["declarations_commit"], CANDIDATE)

    def test_candidate_plan_without_a_declaration_parks_the_release(self):
        deployer = self.planning_releaser({
            "kind": "blocked", "reason": "focused_proof_missing",
            "missing": ["apps/ios/AgentOSContractTests/Fixtures/decisions_shape_broken.json"]})
        with self.assertRaisesRegex(DeployError, "required release proof missing") as caught:
            deployer.observe()
        self.assertIn('"focused_proof_missing"', str(caught.exception))
        self.assertEqual(self.fly.keys(), ["plan"], "nothing is gated or built")
        parked = deployer.observe()
        self.assertEqual((parked["status"], parked["reason"], parked["retry"]),
                         ("deferred", "candidate_gate_failed", "new_commit"))
        self.assertIn("decisions_shape_broken.json", parked["detail"])
        self.assertIn(CANDIDATE, parked["detail"], "the parked detail names the judging commit")

    def assert_unreadable_plan_parks_closed(self, plan):
        deployer = self.planning_releaser(plan)
        with mock.patch("agentos.release_checks.candidate_scope",
                        side_effect=AssertionError("driver-side plan must not run")):
            with self.assertRaisesRegex(DeployError, "required release proof missing") as caught:
                deployer.observe()
        self.assertIn('"candidate_release_plan_unreadable"', str(caught.exception))
        self.assertEqual(self.fly.keys(), ["plan"], "nothing is gated or built")
        parked = deployer.observe()
        self.assertEqual((parked["status"], parked["reason"]), ("deferred", "candidate_gate_failed"))
        self.assertIn("candidate_release_plan_unreadable", parked["detail"])

    def test_candidate_without_a_plan_entry_point_parks_closed(self):
        self.assert_unreadable_plan_parks_closed(lambda argv: subprocess.CompletedProcess(
            argv, 2, "", "error: unrecognized arguments: --plan"))

    def test_candidate_with_a_malformed_plan_parks_closed(self):
        self.assert_unreadable_plan_parks_closed(
            lambda argv: subprocess.CompletedProcess(argv, 0, "{not json", ""))

    def test_red_gate_never_builds(self):
        deployer = self.releaser()
        self.fly.gate_passes = False
        with self.assertRaisesRegex(DeployError, "candidate gate exited 1"):
            deployer.observe()
        self.assertEqual(self.fly.keys(), ["gate"])
        self.assertEqual(self.attestation()["failed_candidate"]["failed_modules"], ["test_alpha"])
        self.assertIsNone(self.machines.watcher())

    def test_running_work_holds_the_release_until_idle_or_the_cap(self):
        # A release cut four planning turns and a reply on 2026-10-28.
        deployer = self.releaser()
        self.work = ["job-1", "mission-2"]
        held = deployer.observe()
        self.assertEqual((held["status"], held["reason"], held["work"]),
                         ("deferred", "work_active", ["job-1", "mission-2"]))
        self.assertEqual(self.fly.keys(), [], "nothing gated or built while work runs")
        since = self.attestation()[core_release.IDLE_HOLD_KEY]["since"]
        self.clock.now += 600
        self.assertEqual(deployer.observe()["held_seconds"], 600)
        self.assertEqual(self.attestation()[core_release.IDLE_HOLD_KEY]["since"], since, "one hold per commit")
        self.work = []
        self.assertEqual(deployer.observe()["status"], "releasing")
        self.assertNotIn(core_release.IDLE_HOLD_KEY, self.attestation())

    def gated_hold(self):
        deployer = self.releaser()
        with mock.patch("agentos.storage.deploy_state.busy", side_effect=[[], ["job-1"]]):
            self.assertEqual(deployer.observe()["reason"], "work_active")
        hold = self.attestation()[core_release.IDLE_HOLD_KEY]
        self.assertEqual(hold["gated_commit"], CANDIDATE)
        return deployer, hold

    def test_release_drain_requires_a_gated_hold_and_enabled_elapsed_threshold(self):
        from agentos.policy import REGISTRY
        entry = REGISTRY[core_release.DRAIN_KEY]
        self.assertEqual((entry.type, entry.default, entry.bounds, entry.category),
                         ("int", 3600, (0, 86400), "delivery"))
        self.assertTrue(entry.description and entry.risk_note)
        self.assertFalse(core_release.release_drain(self.state)["active"])
        self.work = ["job-1"]
        self.releaser().observe()
        self.clock.now += 3601
        self.assertFalse(core_release.release_drain(self.state)["active"], "ungated hold")
        self.work = []
        deployer, hold = self.gated_hold()
        self.assertFalse(core_release.release_drain(self.state)["active"], "young gated hold")
        self.clock.now += 3600
        self.assertEqual(core_release.release_drain(self.state),
                         {"active": True, "commit": CANDIDATE, "held_seconds": 3600})
        (self.state / "policy.json").write_text(json.dumps({core_release.DRAIN_KEY: 0}))
        self.assertFalse(core_release.release_drain(self.state)["active"], "0 disables drain")

    def test_gated_drain_survives_idle_tick_until_release_is_live(self):
        deployer, hold = self.gated_hold()
        self.clock.now += 3601
        self.assertEqual(deployer.observe()["status"], "releasing")
        self.assertEqual(self.attestation()[core_release.IDLE_HOLD_KEY], hold)
        self.assertTrue(core_release.release_drain(self.state)["active"])

    def test_unchanged_live_release_clears_gated_hold_even_while_work_runs(self):
        deployer, hold = self.gated_hold()
        self.clock.now += 3601
        deployer.fetch_candidate = lambda: RELEASED
        self.work = ["job-1"]
        self.assertEqual(deployer.observe()["status"], "unchanged")
        self.assertNotIn(core_release.IDLE_HOLD_KEY, self.attestation())
        self.assertFalse(core_release.release_drain(self.state)["active"])

    def test_newest_candidate_red_gate_clears_older_gated_drain(self):
        deployer, hold = self.gated_hold()
        self.clock.now += 3601
        self.unpin()
        deployer = self.releaser(candidate="d" * 40)
        self.fly.gate_passes = False
        with self.assertRaisesRegex(DeployError, "candidate gate exited 1"):
            deployer.observe()
        kept = self.attestation()[core_release.IDLE_HOLD_KEY]
        self.assertNotIn("gated_commit", kept)
        self.assertEqual(kept["since"], hold["since"], "the same core keeps its hold clock")
        self.assertFalse(core_release.release_drain(self.state)["active"])
        # An already parked newest candidate also releases a stale drain.
        deployer._write_attestation({**self.attestation(), core_release.IDLE_HOLD_KEY: hold})
        self.assertEqual(deployer.observe()["reason"], "candidate_gate_failed")
        self.assertNotIn("gated_commit", self.attestation()[core_release.IDLE_HOLD_KEY])
        self.assertFalse(core_release.release_drain(self.state)["active"])

    def test_a_red_candidate_keeps_the_hold_clock_of_the_same_deployed_core(self):
        # A smoke flake cleared the hold and moved the cap six hours on (2026-11-07).
        self.work = ["job-1"]
        self.assertEqual(self.releaser().observe()["reason"], "work_active")
        since = self.attestation()[core_release.IDLE_HOLD_KEY]["since"]
        self.clock.now += 3600
        self.unpin()
        red = self.releaser(candidate="d" * 40)
        self.fly.gate_passes = False
        with self.assertRaisesRegex(DeployError, "candidate gate exited 1"):
            red.observe()
        self.assertEqual(self.attestation()[core_release.IDLE_HOLD_KEY]["since"], since)
        self.fly.gate_passes = True
        self.clock.now += core_release.IDLE_HOLD_MAX_SECONDS - 3600
        self.assertEqual(self.releaser(candidate="c" * 40).observe()["status"], "releasing")

    def test_release_drain_ignores_unreadable_or_malformed_holds(self):
        for value in ("{", "[]", json.dumps({core_release.IDLE_HOLD_KEY: {"since": 0}}),
                      json.dumps({core_release.IDLE_HOLD_KEY: {
                          "gated_commit": CANDIDATE, "since": "bad"}})):
            with self.subTest(value=value):
                self.config.deployment_file.write_text(value)
                self.assertFalse(core_release.release_drain(self.state)["active"])

    def test_a_newer_commit_keeps_the_hold_clock_of_the_same_deployed_core(self):
        # Each landing used to restart the six-hour clock (2026-10-30).
        self.work = ["job-1"]
        self.assertEqual(self.releaser().observe()["reason"], "work_active")
        self.clock.now += 600
        self.unpin()
        newer = self.releaser(candidate="c" * 40).observe()
        self.assertEqual((newer["commit"], newer["held_seconds"]), ("c" * 40, 600))
        self.clock.now += core_release.IDLE_HOLD_MAX_SECONDS - 600
        self.assertEqual(self.releaser(candidate="c" * 40).observe()["status"], "releasing")

    def test_a_busy_drain_gates_past_the_threshold_and_starts_the_hold(self):
        # Work never went idle, so the gate never ran and the Brain never held
        # new work: the core ran six hours behind main (2026-11-07).
        deployer = self.releaser()
        self.work = ["job-1"]
        self.assertEqual(deployer.observe()["reason"], "work_active")
        self.assertEqual(self.fly.keys(), [], "a young hold does not gate")
        self.clock.now += 3600
        held = deployer.observe()
        self.assertEqual((held["status"], held["reason"]), ("deferred", "work_active"))
        self.assertEqual(self.fly.keys(), ["gate"], "past the threshold the gate runs while work runs")
        self.assertEqual(self.attestation()[core_release.IDLE_HOLD_KEY]["gated_commit"], CANDIDATE)
        self.assertTrue(core_release.release_drain(self.state)["active"])
        self.work = []
        self.assertEqual(deployer.observe()["status"], "releasing")

    def test_a_disabled_drain_never_gates_while_work_runs(self):
        deployer = self.releaser()
        policy = self.state / "policy.json"
        policy.write_text(json.dumps({**json.loads(policy.read_text()), core_release.DRAIN_KEY: 0}))
        self.work = ["job-1"]
        deployer.observe()
        self.clock.now += 7200
        self.assertEqual(deployer.observe()["reason"], "work_active")
        self.assertEqual(self.fly.keys(), [])

    def test_a_hold_never_outlasts_its_cap(self):
        deployer = self.releaser()
        self.work = ["wedged-job"]
        self.assertEqual(deployer.observe()["reason"], "work_active")
        self.clock.now += core_release.IDLE_HOLD_MAX_SECONDS
        self.assertEqual(deployer.observe()["status"], "releasing", "a wedged job cannot hold releases forever")

    def test_work_started_during_the_image_build_holds_the_hand_off(self):
        deployer = self.releaser()
        with mock.patch("agentos.storage.deploy_state.busy", side_effect=[[], [], ["job-1"]]):
            result = deployer.observe()
        self.assertEqual((result["status"], result["reason"], result["work"]),
                         ("deferred", "work_active", ["job-1"]))
        self.assertIsNone(self.machines.watcher(), "nothing handed off while work runs")
        self.assertFalse(deployer.pending_file.exists(), "no release left pending")

    def test_hand_off_releases_once_the_hold_cap_has_passed(self):
        deployer = self.releaser()
        self.work = ["wedged-job"]
        self.assertEqual(deployer.observe()["reason"], "work_active")
        self.clock.now += core_release.IDLE_HOLD_MAX_SECONDS + 1
        with mock.patch("agentos.storage.deploy_state.busy", return_value=["job-1"]) as busy:
            result = deployer.observe()
        self.assertEqual(busy.call_count, 3, "before, during and at hand-off")
        self.assertEqual(result["status"], "releasing")
        self.assertIsNotNone(self.machines.watcher())

    def test_release_waits_for_disk_and_deliveries(self):
        deployer = self.releaser()
        usage = shutil.disk_usage(self.state)._replace(free=1)
        with mock.patch("agentos.deploy.shutil.disk_usage", return_value=usage):
            result = deployer.observe()
        self.assertEqual((result["status"], result["reason"]), ("deferred", "disk_space_below_floor"))
        self.assertEqual(self.fly.keys(), [])

        # A delivery's five-minute access grant would not survive the restart.
        deployer = self.releaser()
        self.deliveries = [["grant-1"]]
        result = deployer.observe()
        result.pop("deployment_timing")
        self.assertEqual(result, {"status": "deferred", "reason": "delivery_in_progress",
                                  "grants": ["grant-1"], "commit": CANDIDATE})
        self.assertEqual(self.fly.keys(), ["gate", "machines", "deploy"])
        self.assertIsNone(self.machines.watcher(), "built, but handed off only after the delivery")
        self.assertEqual(self.delivery_reads, [(DELIVERY_INTENT_WINDOW_SECONDS, True)])
        self.assertIsNone(self.pending(), "a deferred release withdraws its marker")

    def test_release_waits_for_a_running_merge_gate_and_holds_its_lock_through_the_hand_off(self):
        # A release restarted the core while #1427's merge gate ran (2026-11-01).
        # The cycle's own reconcile step takes the gate lock first, so a merge
        # gate can only overlap by starting during the image build and smoke.
        lock = self.state / "candidate-gate.lock"
        gate = os.open(lock, os.O_CREAT | os.O_RDWR, 0o600)
        self.addCleanup(os.close, gate)
        smoke = CoreReleaser._smoke_image

        def merge_gate_starts(this, *args, **kwargs):
            fcntl.flock(gate, fcntl.LOCK_EX)
            return smoke(this, *args, **kwargs)
        deployer = self.releaser()
        with mock.patch.object(core_release, "MERGE_GATE_RELEASE_WAIT_SECONDS", 0.0), \
                mock.patch.object(CoreReleaser, "_smoke_image", merge_gate_starts):
            result = deployer.observe()
        result.pop("deployment_timing", None)
        self.assertEqual(result, {"status": "deferred", "reason": "merge_gate_running", "commit": CANDIDATE})
        self.assertIsNone(self.machines.watcher(), "never handed off under a running gate")
        self.assertIsNone(self.pending(), "nothing published while the gate runs")

        fcntl.flock(gate, fcntl.LOCK_UN)
        held, launch = [], CoreReleaser._launch_watcher

        def probe(this, *args):
            other = os.open(lock, os.O_RDWR)
            try:
                fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
                held.append(False)
            except BlockingIOError:
                held.append(True)
            finally:
                os.close(other)
            return launch(this, *args)
        with mock.patch.object(CoreReleaser, "_launch_watcher", probe):
            result = self.releaser().observe()
        self.assertEqual(result["status"], "releasing")
        self.assertEqual(held, [True], "no new gate can start during the hand-off")
        fcntl.flock(gate, fcntl.LOCK_EX | fcntl.LOCK_NB)  # released once the hand-off returns

    # -- the deploy lock and pipeline retries ---------------------------------

    def test_retries_run_beside_the_protected_check_and_the_gate_and_never_beside_the_swap(self):
        # 2026-11-18: the release held the deploy lock through the protected
        # check and the gate, so Build 01M7PC0P05's retry was refused for 2.5
        # hours and E09 01M7PXXDCV's again at 09:21Z.
        attempts, protected = {}, self.protected.side_effect

        def protected_check(*args, **kwargs):
            attempts["protected_assurance"] = retry_attempt(self.state)
            return protected(*args, **kwargs)
        self.protected.side_effect = protected_check
        deployer = self.releaser()

        def run(argv, **kwargs):
            if "--verdict-path" in argv:
                attempts["candidate_gate"] = retry_attempt(self.state)
            return self.fly(argv, **kwargs)
        deployer._run = run
        refresh, launch = CoreReleaser._check_worker_images, CoreReleaser._launch_watcher

        def worker_moves(this, *args, **kwargs):
            attempts["worker_moves"] = retry_attempt(self.state)
            return refresh(this, *args, **kwargs)

        def watcher_handoff(this, *args):
            attempts["watcher_handoff"] = retry_attempt(self.state)
            return launch(this, *args)
        with deployment_transaction(self.config), \
                mock.patch.object(CoreReleaser, "_check_worker_images", worker_moves), \
                mock.patch.object(CoreReleaser, "_launch_watcher", watcher_handoff):
            result = deployer.observe()
            attempts["rest_of_tick"] = retry_attempt(self.state)
        attempts["until_finalized"] = retry_attempt(self.state)
        self.assertEqual(result["status"], "releasing")
        pending = "retry_pipeline.core_release_pending"
        self.assertEqual(attempts, {
            "protected_assurance": "committed", "candidate_gate": "committed",
            "worker_moves": pending, "watcher_handoff": pending,
            "rest_of_tick": pending, "until_finalized": pending})
        self.assertIsNotNone(self.pending(), "the marker refuses retries until the restarted core finalizes")

    def test_the_swap_waits_for_an_in_flight_retry_to_commit(self):
        events, refresh = [], CoreReleaser._check_worker_images
        deployer = self.releaser()

        def worker_moves(this, *args, **kwargs):
            events.append("worker_moves")
            return refresh(this, *args, **kwargs)
        with deployment_transaction(self.config), retry_in_flight(self.state, events), \
                mock.patch.object(CoreReleaser, "_check_worker_images", worker_moves):
            result = deployer.observe()
        self.assertEqual(result["status"], "releasing")
        self.assertEqual(events, ["retry committed", "worker_moves"],
                         "the protected check and the gate ran with the retry in flight")

    def test_a_retry_that_outlasts_the_bound_defers_the_release_and_nothing_swaps(self):
        holder = os.open(self.config.transaction_lock, os.O_CREAT | os.O_RDWR, 0o600)
        self.addCleanup(os.close, holder)
        fcntl.flock(holder, fcntl.LOCK_SH | fcntl.LOCK_NB)  # fail, never hang, on a regression
        fake_time, polls = lock_wait_clock()
        with deployment_transaction(self.config), mock.patch("agentos.deploy.time", fake_time):
            result = self.releaser().observe()
        result.pop("deployment_timing", None)
        self.assertEqual(result, {"status": "deferred", "reason": "pipeline_retry_running", "commit": CANDIDATE})
        self.assertEqual(sum(polls), ACTIVATION_LOCK_WAIT_SECONDS)
        self.assertNotIn("deploy", self.fly.keys(), "no image built for a release that cannot swap")
        self.assertIsNone(self.machines.watcher())
        self.assertIsNone(self.pending())
        self.assertEqual(self.attestation()[core_release.RELEASE_PIN_KEY]["commit"], CANDIDATE,
                         "the next tick resumes this commit without a second check")

    def test_the_candidate_schema_migrates_before_the_watcher_restarts_the_core(self):
        # 4841f434's schema version reached the core unmigrated: the new serve
        # refused the database and the core restarted until the rollback.
        order, launch = [], CoreReleaser._launch_watcher

        def migrate(this, candidate):
            order.append(("migrate", candidate))
            this._migrated_schema_versions = [1, 2, 3, 4]
            return None

        def watcher(this, *args):
            order.append(("watcher",))
            return launch(this, *args)

        def spawn(*args, **kwargs):
            order.append(("proof", CANDIDATE))
            self.assertIsNotNone(self.pending())
            return self.proof_process
        self.proof_spawn.side_effect = spawn
        with mock.patch.object(CoreReleaser, "migrate_candidate_schema", migrate), \
                mock.patch.object(CoreReleaser, "_launch_watcher", watcher), \
                mock.patch("agentos.storage.schema.expected_versions", return_value=[(1, "a"), (2, "b")]):
            result = self.releaser().observe()
        self.assertEqual(result["status"], "releasing")
        self.assertEqual(order, [("migrate", CANDIDATE), ("proof", CANDIDATE), ("watcher",)])
        self.assertEqual(self.pending()["applied_schema_versions"], [3, 4])
        instruction = json.loads(self.machines.watcher()["config"]["env"][INSTRUCTION_VAR])
        self.assertEqual(instruction["applied_schema_versions"], [3, 4])


    def test_serve_proof_uses_the_candidate_worktree_and_core_serve_environment(self):
        deployer = self.releaser()
        postgres = self.state / 'postgres.json'
        postgres.write_text('{}')
        with mock.patch.dict(os.environ, {'AGENTOS_POSTGRES_CONFIG': '/wrong/database',
                                         'AGENTOS_FLY_API_TOKEN': 'private-fly-token',
                                         'TS_AUTHKEY': 'private-tailnet-key'}):
            proof = deployer._prove_candidate_serve(CANDIDATE, TOKEN)
        self.assertEqual(proof, self.proof_line)
        argv, = self.proof_spawn.call_args.args
        options = self.proof_spawn.call_args.kwargs
        self.assertEqual(argv, [str(self.config.python), '-B', '-m', 'agentos', 'serve',
                                '--startup-proof', '--port', '0'])
        stage = Path(options['cwd'])
        self.assertIn(('worktree', 'add', '--quiet', '--detach', str(stage), CANDIDATE),
                      self.git_calls)
        self.assertIn(('worktree', 'remove', '--force', str(stage)), self.git_calls)
        self.assertFalse(stage.exists())
        self.assertTrue(options['start_new_session'])
        self.assertEqual(options['stderr'], subprocess.STDOUT)
        env = options['env']
        self.assertEqual(env['AGENTOS_STATE_ROOT'], str(self.state))
        self.assertEqual(env['AGENTOS_POSTGRES_CONFIG'], str(postgres))
        self.assertEqual(env['AGENTOS_BRAIN_REPO'], str(self.state / 'deploy-checkout'))
        self.assertNotIn('AGENTOS_FLY_API_TOKEN', env)
        self.assertNotIn('TS_AUTHKEY', env)
        self.proof_process.communicate.assert_called_once_with(
            timeout=core_release.core_supervisor.SERVE_READINESS_TIMEOUT_SECONDS)

    def assert_proof_refused(self, deployer, detail):
        with self.assertRaisesRegex(DeployError, 'core serve refused: serve_startup_failed') as caught:
            deployer.observe()
        self.assertIn(detail, str(caught.exception))
        self.assertNotIn(TOKEN, str(caught.exception))
        self.assertIsNone(self.pending())
        self.assertIsNone(self.machines.watcher())
        self.assertEqual(self.machines.core['config']['image'],
                         'registry.fly.io/agentos-core:deployment-x')
        self.assertFalse(any(method == 'POST' and '/apps/agentos-core/machines/' in url
                             for method, url, _, _ in self.machines.calls))
        failure = self.attestation()['failed_candidate']
        self.assertEqual(failure['commit'], CANDIDATE)
        self.assertIn('serve_startup_failed', failure['detail'])
        self.assertNotIn(TOKEN, failure['detail'])
        stage = Path(self.proof_spawn.call_args.kwargs['cwd'])
        self.assertFalse(stage.exists())
        self.assertIn(('worktree', 'remove', '--force', str(stage)), self.git_calls)

    def test_nonzero_serve_proof_parks_with_redacted_output_without_a_watcher(self):
        self.proof_process.returncode = 1
        self.proof_process.communicate.return_value = (
            'startup refused ' + TOKEN + '\n' + self.proof_line, None)
        self.assert_proof_refused(self.releaser(), 'startup refused [fly-token]')

    def test_missing_serve_proof_parks_with_redacted_output_without_a_watcher(self):
        self.proof_process.communicate.return_value = ('startup stopped ' + TOKEN, None)
        self.assert_proof_refused(self.releaser(), 'missing proof line startup stopped [fly-token]')

    def test_malformed_serve_proof_is_refused(self):
        deployer = self.releaser()
        for output in ('[]', '{bad json',
                       json.dumps({'schema': 'agentos.serve-startup-proof.<redacted>',
                                   'listening': False, 'port': 1234}),
                       self.proof_line.replace('39517', '0')):
            with self.subTest(output=output):
                self.proof_process.communicate.return_value = (output, None)
                with self.assertRaisesRegex(DeployError, 'serve_startup_failed missing proof line'):
                    deployer._prove_candidate_serve(CANDIDATE, TOKEN)

    def test_serve_proof_timeout_kills_the_group_and_never_updates_the_core(self):
        self.proof_process.communicate.side_effect = [
            subprocess.TimeoutExpired('startup-proof', 120),
            ('startup hung ' + TOKEN + '\n' + self.proof_line, None)]
        with mock.patch('agentos.core_release.os.killpg') as kill:
            self.assert_proof_refused(self.releaser(), 'timed out after 120s')
        kill.assert_called_once_with(self.proof_process.pid, signal.SIGKILL)
        self.assertEqual(self.proof_process.communicate.call_args_list,
                         [mock.call(timeout=120.0), mock.call()])

    def test_serve_proof_spawn_failure_is_refused_and_cleans_the_worktree(self):
        self.proof_spawn.side_effect = OSError('cannot execute ' + TOKEN)
        self.assert_proof_refused(self.releaser(), 'cannot execute [fly-token]')

    def test_migration_reporting_only_running_versions_hands_off_an_empty_list(self):
        deployer = self.releaser()
        deployer._migrated_schema_versions = [1, 2]
        with mock.patch("agentos.storage.schema.expected_versions", return_value=[(1, "a"), (2, "b")]):
            self.assertEqual(deployer.observe()["status"], "releasing")
        self.assertEqual(self.pending()["applied_schema_versions"], [])
        instruction = json.loads(self.machines.watcher()["config"]["env"][INSTRUCTION_VAR])
        self.assertEqual(instruction["applied_schema_versions"], [])

    def test_a_failed_schema_migration_defers_without_restarting_the_core(self):
        refusal = {"status": "deferred", "reason": "schema_migration_failed", "commit": CANDIDATE,
                   "detail": {"exit_code": 1, "error": "LockNotAvailable", "sqlstate": "55P03"},
                   "retry": "next_cycle"}
        with mock.patch.object(CoreReleaser, "migrate_candidate_schema", return_value=refusal):
            result = self.releaser().observe()
        result.pop("deployment_timing", None)
        self.assertEqual(result, refusal)
        self.assertIsNone(self.machines.watcher(), "the core is never updated onto an unmigrated schema")
        self.assertIsNone(self.pending(), "a failed migration withdraws the release marker")

    def test_a_delivery_waits_while_a_release_is_pending(self):
        from agentos.deploy import await_core_release
        clock, sleeps = [0.0], []

        def sleep(seconds):
            sleeps.append(seconds)
            clock[0] += seconds
            if len(sleeps) == 3:
                self.pending_file_path().unlink()
        self.assertTrue(await_core_release(self.state, sleep=sleep, monotonic=lambda: clock[0]))
        self.assertEqual(sleeps, [])
        self.pending_file_path().write_text("{}")
        self.assertTrue(await_core_release(self.state, sleep=sleep, monotonic=lambda: clock[0]))
        self.assertEqual(len(sleeps), 3)
        self.pending_file_path().write_text("{}")
        self.assertFalse(await_core_release(self.state, timeout_seconds=20, poll_seconds=5,
                                            sleep=lambda s: clock.__setitem__(0, clock[0] + s),
                                            monotonic=lambda: clock[0]),
                         "a stale marker never stalls delivery forever")

    def pending_file_path(self):
        return self.state / PENDING_NAME

    def test_failed_build_is_retried_on_later_ticks_then_parks(self):
        deployer = self.releaser()
        self.head = RELEASED  # the deploy checkout: the green receipt is reused, not re-gated
        self.fly.build_fails = True
        first = deployer.observe()
        self.assertEqual((first["status"], first["reason"], first["failed_builds"]),
                         ("deferred", "image_build_failed", 1))
        self.assertIn("exited 1: builder refused [fly-token]", first["detail"],
                      "the record carries the build output with the token redacted")
        self.assert_token_confined(first)
        self.assertNotIn("failed_candidate", self.attestation(), "not parked")
        self.assertEqual(self.attestation()[core_release.IMAGE_BUILD_FAILURES_KEY]["count"], 1)
        self.assertIsNone(self.pending(), "nothing was handed off")
        self.assertEqual(deployer.observe()["failed_builds"], 2)
        with self.assertRaisesRegex(DeployError, "image build exited 1.*parked after 3") as raised:
            deployer.observe()
        self.assert_token_confined(raised.exception)
        self.assertEqual(self.attestation()["failed_candidate"]["commit"], CANDIDATE)
        self.assertNotIn(core_release.IMAGE_BUILD_FAILURES_KEY, self.attestation())
        self.assertEqual(deployer.observe()["reason"], "candidate_gate_failed")
        self.assertEqual(self.fly.keys(), ["gate", "machines", "deploy", "machines", "deploy",
                                           "machines", "deploy"], "one build per tick, then parked")

    def test_a_build_that_recovers_releases_and_forgets_the_failures(self):
        deployer = self.releaser()
        self.head = RELEASED
        self.fly.build_fails = True
        self.assertEqual(deployer.observe()["reason"], "image_build_failed")
        self.fly.build_fails = False
        self.assertEqual(deployer.observe()["status"], "releasing")
        self.assertNotIn(core_release.IMAGE_BUILD_FAILURES_KEY, self.attestation())
        self.assertNotIn("failed_candidate", self.attestation())

    def test_image_the_agentos_user_cannot_import_is_refused_before_the_watcher(self):
        deployer = self.releaser()
        self.machines.smoke_exit = 1
        with self.assertRaisesRegex(DeployError, "core_image_import_failed") as raised:
            deployer.observe()
        self.assert_token_confined(raised.exception)
        self.assertIn("core_image_import_failed",
                      self.attestation()["failed_candidate"]["detail"], "parked with the reason")
        self.assertEqual((self.pending(), self.machines.apps["agentos-stage1-probe"]), (None, {}),
                         "no watcher, no pending release, the smoke Machine destroyed")
        self.assertEqual(self.machines.core["image_ref"]["digest"], PREVIOUS)
        self.assertEqual(deployer.observe()["reason"], "candidate_gate_failed", "built once")

    def test_image_smoke_that_never_exits_is_refused_and_destroyed(self):
        deployer = self.releaser()
        self.machines.smoke_exit = None
        with self.assertRaisesRegex(DeployError, "core_image_smoke_timeout"):
            deployer.observe()
        self.assertEqual((self.pending(), self.machines.apps["agentos-stage1-probe"]), (None, {}))

    def smoke_creations(self):
        return [call for call in self.machines.calls
                if call[0] == "POST" and call[1].endswith("/agentos-stage1-probe/machines")
                and call[2]["config"]["init"] == {"cmd": core_release.SMOKE_CMD}]

    def test_smoke_waits_for_the_registry_to_serve_the_pushed_manifest(self):
        deployer = self.releaser()
        self.machines.smoke_unresolvable = 2
        started = self.clock.monotonic()
        result = deployer.observe()
        self.assertEqual(result["status"], "releasing")
        self.assertEqual(len(self.smoke_creations()), 3, "two MANIFEST_UNKNOWN answers, then a run")
        self.assertEqual(self.clock.monotonic() - started,
                         2 * core_release.IMAGE_RESOLVE_POLL_SECONDS)
        self.assertEqual(len(self.machines.smoke_configs), 1, "the image ran once")
        self.assertEqual(self.pending()["image_digest"], BUILT)

    def test_image_the_registry_never_serves_is_parked_as_unresolvable(self):
        deployer = self.releaser()
        self.machines.smoke_unresolvable = 10_000
        started = self.clock.monotonic()
        with self.assertRaisesRegex(DeployError, "core_image_unresolvable") as raised:
            deployer.observe()
        self.assert_token_confined(raised.exception)
        detail = self.attestation()["failed_candidate"]["detail"]
        self.assertIn("core_image_unresolvable", detail, "parked as unresolvable")
        self.assertIn(f"registry.fly.io/agentos-core@{BUILT}", detail, "names the reference")
        self.assertNotIn("core_image_import_failed", detail, "not a smoke failure")
        self.assertLessEqual(self.clock.monotonic() - started,
                             core_release.IMAGE_RESOLVE_TIMEOUT_SECONDS
                             + core_release.IMAGE_RESOLVE_POLL_SECONDS, "bounded wait")
        self.assertGreater(len(self.smoke_creations()), 1, "retried")
        self.assertEqual((self.pending(), self.machines.apps["agentos-stage1-probe"],
                          self.machines.smoke_configs), (None, {}, []),
                         "no watcher, no pending release, nothing ran")
        self.assertEqual(deployer.observe()["reason"], "candidate_gate_failed", "built once")

    def test_other_smoke_refusals_park_at_once(self):
        deployer = self.releaser()
        self.machines.refuse_smoke = True
        with self.assertRaisesRegex(DeployError, "image smoke could not start"):
            deployer.observe()
        self.assertEqual(len(self.smoke_creations()), 1, "no retry for a plain refusal")
        self.assertEqual(self.pending(), None)

    def test_release_binds_the_digest_the_registry_resolved_for_the_smoke_run(self):
        resolved = "sha256:" + "3" * 64
        deployer = self.releaser()
        self.machines.smoke_resolved_digest = resolved
        result = deployer.observe()
        self.assertEqual(result["image_digest"], resolved)
        pending = self.pending()
        self.assertEqual((pending["image_digest"], pending["image"]),
                         (resolved, f"registry.fly.io/agentos-core@{resolved}"))
        instruction = json.loads(self.machines.watcher()["config"]["env"][INSTRUCTION_VAR])
        self.assertEqual((instruction["image_digest"], instruction["image"]),
                         (resolved, f"registry.fly.io/agentos-core@{resolved}"),
                         "the watcher releases the bytes that passed the smoke")
        [(_smoke_id, smoke)] = self.machines.smoke_configs
        self.assertEqual(smoke["config"]["image"], f"registry.fly.io/agentos-core@{BUILT}",
                         "the smoke pulled the digest the build printed")

    def test_the_watcher_receives_the_check_cell_pin_that_moves(self):
        deployer, _ = self.check_image_releaser()
        (self.state / "policy.json").write_text(json.dumps({
            POLICY_KEY: True, "deploy.core_release_worker_images": True}))
        cell = {"AGENTOS_FLY_CHECK_IMAGE":
                f"registry.fly.io/agentos-exec-claude:worker-{CANDIDATE[:12]}@sha256:" + "4" * 64}
        data = self.attestation()
        data["worker_build"] = {"commit": CANDIDATE, "image": cell["AGENTOS_FLY_CHECK_IMAGE"]}
        self.config.deployment_file.write_text(json.dumps(data))
        with mock.patch("agentos.worker_release.refresh", return_value=None):
            self.assertEqual(deployer.observe()["status"], "releasing")
        instruction = json.loads(self.machines.watcher()["config"]["env"][INSTRUCTION_VAR])
        self.assertEqual(instruction["env"], cell, "the pin moves with the core image")
        self.assertEqual(self.pending()["env"], cell)

    def test_required_check_update_without_a_successful_build_defers_before_watcher(self):
        deployer, _ = self.check_image_releaser()
        (self.state / "policy.json").write_text(json.dumps({
            POLICY_KEY: True, "deploy.core_release_worker_images": True}))
        with mock.patch("agentos.worker_release.refresh", return_value=None):
            result = deployer.observe()
        self.assertEqual((result["status"], result["reason"]),
                         ("deferred", "check_image_update_failed"))
        self.assertIsNone(self.pending())
        self.assertIsNone(self.machines.watcher())
        self.assertEqual(self.attestation()["fly_core"]["deployed_commit"], RELEASED)
        self.assertNotIn("failed_candidate", self.attestation())

    def test_check_update_preparation_error_defers_and_can_retry(self):
        deployer = self.releaser()
        with mock.patch.object(deployer, "_moved_env", side_effect=OSError("attestation unavailable")):
            result = deployer.observe()
        self.assertEqual(result["reason"], "check_image_update_failed")
        self.assertIn("attestation unavailable", result["detail"])
        self.assertIsNone(self.pending())
        self.assertIsNone(self.machines.watcher())
        self.assertNotIn("failed_candidate", self.attestation())
        self.assertEqual(deployer.observe()["status"], "releasing")

    def test_snapshot_modes_follow_git_not_the_umask(self):
        root = Path(self.temp.name) / "snapshot"
        (root / "pkg").mkdir(parents=True, mode=0o700)
        (root / "pkg" / "mod.py").write_text("")
        (root / "pkg" / "mod.py").chmod(0o600)
        (root / "run.sh").write_text("")
        (root / "run.sh").chmod(0o700)
        (root / "outside").symlink_to("/etc/hosts")
        before = os.stat("/etc/hosts").st_mode
        core_release.normalize_snapshot_modes(root)
        self.assertEqual([oct(path.stat().st_mode & 0o777) for path in
                          (root, root / "pkg", root / "pkg" / "mod.py", root / "run.sh")],
                         ["0o755", "0o755", "0o644", "0o755"])
        self.assertEqual(os.stat("/etc/hosts").st_mode, before, "symlinks are not followed")

    def test_refused_watcher_leaves_no_pending_release_behind(self):
        deployer = self.releaser()
        self.machines.refuse_watcher = True
        with self.assertRaisesRegex(DeployError, "release watcher could not start") as raised:
            deployer.observe()
        self.assert_token_confined(raised.exception)
        self.assertIsNone(self.pending())
        self.assertEqual(self.attestation()["failed_candidate"]["commit"], CANDIDATE)
        self.assertEqual(self.attestation()["fly_core"]["deployed_commit"], RELEASED)

    def test_two_core_machines_refuse_the_release(self):
        deployer = self.releaser()
        self.fly.machines = 2
        with self.assertRaisesRegex(DeployError, "expected exactly one"):
            deployer.observe()
        self.assertEqual(self.fly.keys(), ["gate", "machines"])

    # -- the watcher Machine ---------------------------------------------------

    def instruction(self):
        return {"app": "agentos-core", "machine_id": "e780", "candidate": CANDIDATE,
                "image": f"registry.fly.io/agentos-core@{BUILT}", "image_digest": BUILT,
                "previous_digest": PREVIOUS, "timeout_seconds": 60.0}

    def watch(self, machines, **instruction):
        api = MachinesApi(app="agentos-core", token=TOKEN, http=machines)
        return watch({**self.instruction(), **instruction}, api, clock=self.clock.monotonic,
                     sleep=self.clock.sleep, now=self.clock.time)

    def test_watcher_updates_the_machine_and_reports_health_observed_after_the_update(self):
        machines = FakeMachines(self.clock)
        guest = {"cpu_kind": "performance", "cpus": 8, "memory_mb": 16384}
        verdict = self.watch(machines, guest=guest)
        self.assertEqual((verdict["outcome"], verdict["rollback"]), ("healthy", {"taken": False}))
        updates = [(method, payload) for method, url, payload, _ in machines.calls
                   if method == "POST"]
        self.assertEqual(len(updates), 1)
        self.assertEqual(updates[0][1]["config"]["image"], f"registry.fly.io/agentos-core@{BUILT}")
        self.assertEqual(updates[0][1]["config"]["mounts"], [{"volume": "vol_core", "path": "/data"}])
        self.assertEqual(machines.core["image_ref"]["digest"], BUILT)
        self.assertEqual(machines.core["config"]["guest"], guest)
        self.assertGreater(verdict["checks"][0]["updated_at"], verdict["issued_at"],
                           "a check from before the update is not health")
        self.assertGreater(verdict["healthy_at"], verdict["issued_at"])

    def test_watcher_restores_the_previous_configuration_when_readiness_never_passes(self):
        machines = FakeMachines(self.clock)
        machines.unready.add(BUILT)
        before = dict(machines.core["config"]["guest"])
        verdict = self.watch(machines, guest={"cpu_kind": "performance", "cpus": 8, "memory_mb": 16384})
        self.assertEqual(verdict["outcome"], "restored")
        self.assertEqual(verdict["rollback"]["status"], "restored")
        self.assertEqual(verdict["rollback"]["image_digest"], PREVIOUS)
        updates = [payload["config"]["image"] for method, url, payload, _ in machines.calls
                   if method == "POST"]
        self.assertEqual(updates, [f"registry.fly.io/agentos-core@{BUILT}", CORE_IMAGE],
                         "restored by digest, not by the tag the configuration named")
        self.assertEqual(machines.core["image_ref"]["digest"], PREVIOUS)
        self.assertEqual(machines.core["config"]["env"], {"A": "1"}, "the exact prior config")
        self.assertEqual(machines.core["config"]["guest"], before)
        self.assertGreaterEqual(verdict["rollback"]["issued_at"], verdict["issued_at"] + 60.0)

    def test_watcher_refuses_health_when_fly_ignores_the_declared_size(self):
        machines = FakeMachines(self.clock)
        machines.ignore_guest = True
        verdict = self.watch(machines, guest={"cpu_kind": "performance", "cpus": 8, "memory_mb": 16384})
        self.assertEqual(verdict["outcome"], "restored")
        self.assertEqual(machines.core["image_ref"]["digest"], PREVIOUS)

    def test_core_vm_configuration_refuses_missing_or_invalid_size(self):
        for text in ('', '[[vm]]\nsize="unknown"\nmemory="16gb"',
                     '[[vm]]\nsize="performance-8x"\nmemory="0gb"'):
            with self.subTest(text=text):
                (self.repo / FLY_CORE_CONFIG).write_text(text)
                with self.assertRaisesRegex(DeployError, "VM configuration is invalid"):
                    core_release._core_guest(self.repo)

    def test_watcher_moves_the_check_cell_pin_with_the_image_and_restores_both(self):
        cell = {"AGENTOS_FLY_CHECK_IMAGE": "registry.fly.io/agentos-exec-claude:worker-c@sha256:" + "c" * 64}
        old = {"A": "1", "AGENTOS_FLY_CHECK_IMAGE": "previous-check-pin"}
        for healthy in (True, False):
            with self.subTest(healthy=healthy):
                machines = FakeMachines(self.clock)
                machines.core["config"]["env"] = old
                if not healthy:
                    machines.unready.add(BUILT)
                verdict = self.watch(machines, env=cell)
                updates = [payload["config"] for method, url, payload, _ in machines.calls if method == "POST"]
                self.assertEqual(updates[0]["env"], {**old, **cell})
                self.assertEqual(updates[0]["image"], f"registry.fly.io/agentos-core@{BUILT}")
                self.assertEqual(verdict["outcome"], "healthy" if healthy else "restored")
                expected = {**old, **cell} if healthy else old
                self.assertEqual(machines.core["config"]["env"], expected)
                self.assertEqual(machines.core["image_ref"]["digest"], BUILT if healthy else PREVIOUS)

    def test_empty_applied_versions_restore_the_exact_previous_configuration(self):
        machines = FakeMachines(self.clock)
        machines.unready.add(BUILT)
        previous = {**machines.core["config"], "image": CORE_IMAGE}
        verdict = self.watch(machines, applied_schema_versions=[])
        self.assertEqual(verdict["outcome"], "restored")
        self.assertTrue(verdict["rollback"]["taken"])
        self.assertEqual(machines.core["config"], previous)

    def test_migrated_candidate_is_held_with_its_last_state_and_checks_without_restore(self):
        for stopped, refuse in ((False, False), (True, False), (True, True)):
            with self.subTest(stopped=stopped, refuse_start=refuse):
                machines = FakeMachines(self.clock)
                machines.unready.add(BUILT)
                machines.refuse_start = refuse
                if stopped:
                    machines.leave_stopped.add(BUILT)
                verdict = self.watch(machines, applied_schema_versions=[35, 36])
                self.assertEqual((verdict["outcome"], verdict["rollback"]), ("held", {"taken": False}))
                self.assertEqual(verdict["applied_schema_versions"], [35, 36])
                self.assertIn(BUILT, verdict["detail"])
                self.assertIn("[35, 36]", verdict["detail"])
                state = "stopped" if refuse else "started"
                self.assertIn(f"state={state}", verdict["detail"])
                self.assertIn(json.dumps(verdict["observed"]["checks"], sort_keys=True), verdict["detail"])
                self.assertEqual(verdict["observed"]["state"], state)
                if not refuse:
                    self.assertEqual(verdict["observed"]["checks"][0]["status"], "critical")
                else:
                    self.assertIn("candidate start refused", verdict["detail"])
                self.assertNotIn(TOKEN, json.dumps(verdict))
                updates = [payload for method, url, payload, _ in machines.calls
                           if method == "POST" and url.endswith("/machines/e780")]
                self.assertEqual(len(updates), 1, "the candidate update is never followed by restore")
                starts = [url for method, url, *_ in machines.calls if url.endswith("/start")]
                self.assertEqual(len(starts), int(stopped), "start a stopped candidate exactly once")
                self.assertEqual(machines.core["image_ref"]["digest"], BUILT)

    def test_migrated_candidate_can_pass_readiness_after_being_started(self):
        machines = FakeMachines(self.clock)
        machines.leave_stopped.add(BUILT)
        verdict = self.watch(machines, applied_schema_versions=[35])
        self.assertEqual(verdict["outcome"], "healthy")
        self.assertFalse(verdict["rollback"]["taken"])
        self.assertEqual(machines.core["state"], "started")

    def test_watch_entrypoint_exits_5_and_publishes_the_exact_held_failure(self):
        machines = FakeMachines(self.clock)
        machines.unready.add(BUILT)
        watcher = {"id": "w9", "state": "started", "config": {"metadata": {}}}
        machines.apps["agentos-stage1-probe"]["w9"] = watcher
        instruction = {**self.instruction(), "applied_schema_versions": [35, 36]}
        environ = {INSTRUCTION_VAR: json.dumps(instruction), "FLY_API_TOKEN": TOKEN,
                   "FLY_APP_NAME": "agentos-stage1-probe", "FLY_MACHINE_ID": "w9"}
        output = io.StringIO()
        timed_watch = lambda inst, api: watch(inst, api, clock=self.clock.monotonic,
                                             sleep=self.clock.sleep, now=self.clock.time)
        with mock.patch("agentos.runner.fly_gate.machines_http", machines), \
                mock.patch.object(core_release, "watch", timed_watch):
            code = core_release.main(["watch"], environ=environ, stdout=output)
        self.assertEqual(code, 5)
        self.assertEqual(code, EXIT_CODES["held"])
        verdict = json.loads(watcher["config"]["metadata"][VERDICT_KEY])
        self.assertEqual(verdict, json.loads(output.getvalue())["core_release"])
        self.assertEqual(verdict["outcome"], "held")
        self.assertIn(BUILT, verdict["detail"])
        self.assertIn("[35, 36]", verdict["detail"])

    def test_watcher_reports_a_failed_rollback_and_an_unexpected_machine(self):
        machines = FakeMachines(self.clock)
        machines.unready.update({BUILT, PREVIOUS})
        verdict = self.watch(machines)
        self.assertEqual((verdict["outcome"], verdict["rollback"]["status"]),
                         ("rollback_failed", "failed"))
        machines = FakeMachines(self.clock)
        machines.core["image_ref"]["digest"] = "sha256:" + "3" * 64
        verdict = self.watch(machines)
        self.assertEqual((verdict["outcome"], verdict["detail"]),
                         ("aborted", "machine_changed_before_update"))
        self.assertEqual([m for m, *_ in machines.calls], ["GET"], "nothing was changed")
        machines = FakeMachines(self.clock)
        machines.refuse_update = True
        verdict = self.watch(machines)
        self.assertEqual(verdict["outcome"], "aborted")
        self.assertNotIn(TOKEN, verdict["detail"])

    def test_watcher_starts_a_restored_machine_that_fly_left_stopped(self):
        machines = FakeMachines(self.clock)
        machines.unready.add(BUILT)
        machines.leave_stopped.add(PREVIOUS)
        verdict = self.watch(machines)
        self.assertEqual((verdict["outcome"], verdict["rollback"]["status"]),
                         ("restored", "restored"))
        starts = [url for method, url, *_ in machines.calls if url.endswith("/start")]
        self.assertEqual(starts, ["https://api.machines.dev/v1/apps/agentos-core/machines/e780/start"])
        self.assertGreater(verdict["rollback"]["started"]["issued_at"],
                           verdict["rollback"]["issued_at"])
        self.assertEqual((machines.core["state"], machines.core["image_ref"]["digest"]),
                         ("started", PREVIOUS))
        self.assertGreater(verdict["rollback"]["checks"][0]["updated_at"],
                           verdict["rollback"]["started"]["issued_at"])

    def test_watcher_exits_3_when_the_stopped_restored_machine_refuses_to_start(self):
        machines = FakeMachines(self.clock)
        machines.unready.add(BUILT)
        machines.leave_stopped.add(PREVIOUS)
        machines.refuse_start = True
        watcher = {"id": "w9", "state": "started", "config": {"image": CORE_IMAGE, "metadata": {}}}
        machines.apps["agentos-stage1-probe"]["w9"] = watcher
        environ = {INSTRUCTION_VAR: json.dumps(self.instruction()), "FLY_API_TOKEN": TOKEN,
                   "FLY_APP_NAME": "agentos-stage1-probe", "FLY_MACHINE_ID": "w9"}
        started = self.clock.monotonic()
        with mock.patch("agentos.runner.fly_gate.machines_http", machines):
            with mock.patch.object(core_release, "watch", lambda inst, api: self.watch(machines)):
                code = core_release.main(["watch"], environ=environ, stdout=io.StringIO())
        self.assertEqual(code, EXIT_CODES["rollback_failed"])
        self.assertEqual(code, 3)
        verdict = json.loads(watcher["config"]["metadata"][VERDICT_KEY])
        self.assertEqual((verdict["outcome"], verdict["rollback"]["status"]),
                         ("rollback_failed", "failed"))
        self.assertIn("stayed stopped: start refused", verdict["detail"])
        self.assertNotIn(TOKEN, json.dumps(verdict))
        self.assertLess(self.clock.monotonic() - started, 60.0 + 30.0,
                        "a refused start ends the wait without a second full window")

    def test_watch_entrypoint_publishes_the_verdict_as_its_own_metadata_and_exit_code(self):
        machines = FakeMachines(self.clock)
        machines.unready.add(BUILT)
        watcher = {"id": "w9", "state": "started", "config": {"image": CORE_IMAGE, "metadata": {}}}
        machines.apps["agentos-stage1-probe"]["w9"] = watcher
        environ = {INSTRUCTION_VAR: json.dumps(self.instruction()), "FLY_API_TOKEN": TOKEN,
                   "FLY_APP_NAME": "agentos-stage1-probe", "FLY_MACHINE_ID": "w9"}
        output = io.StringIO()
        with mock.patch("agentos.runner.fly_gate.machines_http", machines):
            with mock.patch.object(core_release, "watch", lambda inst, api: self.watch(machines)):
                code = core_release.main(["watch"], environ=environ, stdout=output)
        self.assertEqual(code, EXIT_CODES["restored"])
        verdict = json.loads(watcher["config"]["metadata"][VERDICT_KEY])
        self.assertEqual(verdict["outcome"], "restored")
        self.assertEqual(json.loads(output.getvalue())["core_release"]["outcome"], "restored")
        self.assertEqual(core_release.main(["watch"], environ={}, stdout=output), 64)
        self.assertEqual(core_release.main(["other"], environ=environ, stdout=output), 64)

    # -- finalization after the restart ------------------------------------------

    def pending_release(self, deployer, *, verdict, core_digest, stamp_commit,
                        watcher_state="stopped", gate=None, applied=()):
        """The state a restarted core finds: pending record, watcher, stamp."""
        pending = {"schema": "agentos.core-release-pending.v1", "app": "agentos-core",
                   "machine_id": "e780", "volume": "vol_core", "candidate": CANDIDATE,
                   "tree": TREE, "image": f"registry.fly.io/agentos-core@{BUILT}",
                   "image_digest": BUILT, "previous_commit": RELEASED,
                   "previous_digest": PREVIOUS, "timeout_seconds": 60.0,
                   "applied_schema_versions": list(applied),
                   "issued_at": self.clock.time() - 120, "watcher_app": "agentos-stage1-probe",
                   "watcher_machine_id": "w5", "gate": gate or {"passed": True}, "fast_path": False}
        (self.state / PENDING_NAME).write_text(json.dumps(pending))
        metadata = {VERDICT_KEY: json.dumps(verdict)} if verdict else {}
        self.machines.apps["agentos-stage1-probe"]["w5"] = {
            "id": "w5", "state": watcher_state, "events": [],
            "config": {"image": CORE_IMAGE, "metadata": metadata}}
        self.machines.core["image_ref"]["digest"] = core_digest
        self.stamp.write_text(json.dumps({"commit": stamp_commit, "tree": TREE}))
        self.head = stamp_commit

    def test_healthy_verdict_on_the_new_image_records_attestation_evidence_and_receipts(self):
        deployer, hold = self.gated_hold()
        self.clock.now += 3601
        self.fly.calls.clear()
        verdict = {"outcome": "healthy", "image_digest": BUILT, "rollback": {"taken": False},
                   "issued_at": 1.0, "healthy_at": 2.0, "checks": []}
        self.pending_release(deployer, verdict=verdict, core_digest=BUILT, stamp_commit=CANDIDATE)
        result = deployer.observe()
        self.assertEqual((result["status"], result["commit"], result["image_digest"],
                          result["machine_id"]), ("deployed", CANDIDATE, BUILT, "e780"))
        self.assertEqual(self.fly.calls, [], "no gate, build or CLI call while finalizing")
        attestation = self.attestation()
        self.assertNotIn(core_release.IDLE_HOLD_KEY, attestation)
        self.assertFalse(core_release.release_drain(self.state)["active"])
        self.assertEqual(attestation["deployed_commit"], CANDIDATE)
        self.assertEqual({key: attestation["fly_core"][key] for key in (
            "deployed_commit", "image_digest", "machine_id", "volume", "watcher_machine_id")},
            {"deployed_commit": CANDIDATE, "image_digest": BUILT, "machine_id": "e780",
             "volume": "vol_core", "watcher_machine_id": "w5"})
        self.assertNotIn("failed_candidate", attestation)
        self.assertIn(("reset", "--hard", CANDIDATE), self.git_calls)
        evidence = json.loads(Path(result["evidence"]).read_text())
        self.assertEqual(Path(result["evidence"]),
                         self.state / "verification-evidence" / "deploy" / f"{CANDIDATE}.release.json")
        self.assertEqual((evidence["status"], evidence["commit"], evidence["image_digest"],
                          evidence["previous_digest"], evidence["rollback"]),
                         ("deployed", CANDIDATE, BUILT, PREVIOUS, {"taken": False}))
        self.assertEqual(evidence["verdict"]["outcome"], "healthy")
        self.assertEqual(evidence["observed"]["build_stamp"]["commit"], CANDIDATE)
        self.assertEqual(evidence["observed"]["checks"][0]["status"], "passing")
        deployer.record_deploy_receipts.assert_called_once()
        previous, candidate, health = deployer.record_deploy_receipts.call_args.args
        self.assertEqual((previous, candidate, health["status"], health["commit"]),
                         (RELEASED, CANDIDATE, "ready", CANDIDATE))
        deployer.sync_remote_checkouts.assert_called_once_with(CANDIDATE)
        self.assertIsNone(self.pending())
        self.assertIsNone(self.machines.watcher(), "the watcher Machine is destroyed")
        self.assert_token_confined(result)
        # The next tick is an ordinary unchanged observation of the new commit.
        deployer.fetch_candidate = lambda: CANDIDATE
        self.assertEqual(deployer.observe()["status"], "unchanged")

    def test_rolled_back_release_parks_the_candidate_with_the_rollback_in_evidence(self):
        deployer = self.releaser()
        verdict = {"outcome": "restored", "detail": "readiness not observed within the window",
                   "rollback": {"taken": True, "image_digest": PREVIOUS, "status": "restored"}}
        self.pending_release(deployer, verdict=verdict, core_digest=PREVIOUS, stamp_commit=RELEASED)
        result = deployer.observe()
        self.assertEqual((result["status"], result["reason"], result["outcome"], result["retry"]),
                         ("deferred", "core_release_failed", "restored", "new_commit"))
        self.assertEqual(result["rollback"]["status"], "restored")
        attestation = self.attestation()
        self.assertEqual(attestation["fly_core"]["deployed_commit"], RELEASED, "nothing moved")
        self.assertEqual(attestation["failed_candidate"]["commit"], CANDIDATE)
        self.assertIn("restored", attestation["failed_candidate"]["detail"])
        evidence = json.loads((self.state / "verification-evidence" / "deploy"
                               / f"{CANDIDATE}.release.json").read_text())
        self.assertEqual((evidence["status"], evidence["rollback"]["taken"]), ("failed", True))
        self.assertIsNone(self.pending())
        self.assertIsNone(self.machines.watcher())
        deployer.record_deploy_receipts.assert_not_called()
        # Parked until a new commit: the same candidate is not rebuilt.
        self.assertEqual(deployer.observe()["reason"], "candidate_gate_failed")
        self.assertEqual(self.fly.calls, [])

    def test_restored_verdict_with_the_core_stopped_is_a_failed_rollback_that_pages(self):
        from agentos import system_health
        deployer = self.releaser()
        verdict = {"outcome": "restored", "detail": "readiness not observed within the window",
                   "rollback": {"taken": True, "image_digest": PREVIOUS, "status": "restored"}}
        self.pending_release(deployer, verdict=verdict, core_digest=PREVIOUS, stamp_commit=RELEASED)
        self.machines.core["state"] = "stopped"
        result = deployer.observe()
        self.assertEqual((result["status"], result["reason"], result["outcome"]),
                         ("deferred", "core_release_failed", "rollback_failed"))
        self.assertIn("restored but the core Machine is stopped", result["detail"])
        evidence = json.loads((self.state / "verification-evidence" / "deploy"
                               / f"{CANDIDATE}.release.json").read_text())
        self.assertEqual((evidence["status"], evidence["verdict"]["watcher_outcome"]),
                         ("failed", "restored"))
        self.assertIsNotNone(self.machines.watcher(), "the watcher is kept for diagnosis")
        episode = system_health.deploy_gate_episode(self.state)
        self.assertEqual(episode[0], CANDIDATE, "serve's pager raises a BLOCKED card")
        self.assertIn("rollback_failed", episode[1]["detail"])

    def test_held_verdict_parks_with_exact_failure_and_evidence_and_keeps_the_watcher(self):
        from agentos import system_health
        deployer = self.releaser()
        self.machines.unready.add(BUILT)
        verdict = self.watch(self.machines, applied_schema_versions=[35, 36])
        self.pending_release(deployer, verdict=verdict, core_digest=BUILT,
                             stamp_commit=CANDIDATE, applied=[35, 36])
        result = deployer.observe()
        self.assertEqual((result["status"], result["reason"], result["outcome"], result["retry"]),
                         ("deferred", "core_release_failed", "held", "new_commit"))
        self.assertEqual(result["detail"], verdict["detail"])
        failure = self.attestation()["failed_candidate"]
        self.assertEqual((failure["commit"], failure["detail"]), (CANDIDATE, verdict["detail"]))
        self.assertIn("held", failure["detail"])
        self.assertIn("[35, 36]", failure["detail"])
        self.assertEqual(self.attestation()["fly_core"]["deployed_commit"], RELEASED)
        evidence = json.loads((self.state / "verification-evidence" / "deploy"
                               / f"{CANDIDATE}.release.json").read_text())
        self.assertEqual(evidence["status"], "failed")
        self.assertEqual(evidence["verdict"], verdict)
        self.assertEqual(evidence["applied_schema_versions"], [35, 36])
        self.assertEqual(evidence["rollback"], {"taken": False})
        self.assertEqual(system_health.deploy_gate_episode(self.state)[1]["detail"], verdict["detail"])
        self.assertIsNotNone(self.machines.watcher())
        self.assertIsNone(self.pending())
        deployer.record_deploy_receipts.assert_not_called()
        deployer.sync_remote_checkouts.assert_not_called()
        self.assertEqual(deployer.observe()["reason"], "candidate_gate_failed")
        self.assertEqual(self.machines.core["image_ref"]["digest"], BUILT)

    def test_held_exit_code_without_metadata_still_records_the_schema_failure(self):
        deployer = self.releaser()
        self.pending_release(deployer, verdict=None, core_digest=BUILT,
                             stamp_commit=CANDIDATE, applied=[35])
        self.machines.apps["agentos-stage1-probe"]["w5"]["events"] = [
            {"type": "exit", "request": {"exit_event": {"exit_code": 5}}}]
        result = deployer.observe()
        self.assertEqual(result["outcome"], "held")
        self.assertIn(BUILT, result["detail"])
        self.assertIn("[35]", result["detail"])
        self.assertEqual(result["rollback"], {"taken": False})
        self.assertIsNotNone(self.machines.watcher())
        deployer.record_deploy_receipts.assert_not_called()

    def test_lost_watcher_is_decided_by_what_the_core_actually_runs(self):
        deployer = self.releaser()
        self.pending_release(deployer, verdict=None, core_digest=BUILT, stamp_commit=CANDIDATE)
        del self.machines.apps["agentos-stage1-probe"]["w5"]
        result = deployer.observe()
        self.assertEqual(result["status"], "deployed")
        evidence = json.loads(Path(result["evidence"]).read_text())
        self.assertEqual(evidence["verdict"]["outcome"], "unobserved")
        self.assertEqual(evidence["watcher"]["state"], "unobservable")

        deployer = self.releaser()
        self.pending_release(deployer, verdict=None, core_digest=PREVIOUS, stamp_commit=RELEASED)
        result = deployer.observe()
        self.assertEqual((result["status"], result["outcome"]), ("deferred", "unobserved"))
        self.assertEqual(self.attestation()["failed_candidate"]["commit"], CANDIDATE)
        self.assertIsNotNone(self.machines.apps["agentos-stage1-probe"].get("w5"),
                             "an unexplained watcher is kept for inspection")

    def test_finalization_refuses_a_healthy_image_on_the_wrong_vm(self):
        for verdict in (None, {"outcome": "healthy"}):
            with self.subTest(verdict=verdict):
                deployer = self.releaser()
                self.pending_release(deployer, verdict=verdict, core_digest=BUILT, stamp_commit=CANDIDATE)
                pending = self.pending()
                pending["guest"] = {"cpu_kind": "performance", "cpus": 8, "memory_mb": 16384}
                (self.state / PENDING_NAME).write_text(json.dumps(pending))
                result = deployer.observe()
                self.assertEqual(result["reason"], "core_release_failed")
                self.assertIn("VM configuration", result["detail"])
                deployer.record_deploy_receipts.assert_not_called()

    def test_exit_code_stands_in_for_missing_metadata_and_a_running_watcher_waits(self):
        deployer = self.releaser()
        self.pending_release(deployer, verdict=None, core_digest=PREVIOUS, stamp_commit=RELEASED)
        self.machines.apps["agentos-stage1-probe"]["w5"]["events"] = [
            {"type": "exit", "request": {"exit_event": {"exit_code": EXIT_CODES["restored"]}}}]
        result = deployer.observe()
        self.assertEqual((result["status"], result["outcome"]), ("deferred", "restored"))

        deployer = self.releaser()
        self.pending_release(deployer, verdict=None, core_digest=PREVIOUS, stamp_commit=RELEASED,
                             watcher_state="started")
        result = deployer.observe()
        self.assertEqual((result["status"], result["watcher_state"]), ("releasing", "started"))
        self.assertIsNotNone(self.pending())
        self.clock.now += 60.0 * 2 + 300.0 + 1
        result = deployer.observe()
        self.assertEqual((result["status"], result["outcome"]), ("deferred", "unobserved"))

    # -- bootstrap -----------------------------------------------------------------

    def test_bootstrap_clones_the_source_attests_the_stamp_commit_and_seeds_the_release(self):
        shutil.rmtree(self.repo)
        self.repo.mkdir()
        self.config.deployment_file.unlink()
        self.fly, self.machines = FakeFly(), FakeMachines(self.clock)
        deployer = CoreReleaser(self.config, http=self.machines, build_stamp_path=self.stamp,
                                run=self.fly)
        calls = []

        def git(*args, cwd=None, check=True):
            calls.append((args, cwd))
            if args[0] == "worktree":
                (self.repo / ".git").write_text("gitdir: source\n")
            return subprocess.CompletedProcess([], 0, "", "")
        deployer.git = mock.Mock(side_effect=git)
        deployer._output = mock.Mock(side_effect=lambda *args, cwd=None: (
            str(self.source / ".git") if args[0] == "rev-parse" and "--git-common-dir" in args
            else "" if args[0] == "status" else RELEASED))
        deployer._bootstrap("btmerr/agent-os-v1", {"commit": RELEASED, "tree": TREE})
        self.assertEqual(calls, [
            (("clone", "--quiet", "https://github.com/btmerr/agent-os-v1.git", str(self.source)),
             self.state),
            (("fetch", "--quiet", "origin", "main"), self.source),
            (("worktree", "add", "--quiet", "--detach", str(self.repo), RELEASED), self.source)])
        attestation = self.attestation()
        self.assertEqual({key: attestation[key] for key in (
            "schema", "deployed_commit", "checkout", "source_repository", "remote")},
            {"schema": 1, "deployed_commit": RELEASED, "checkout": str(self.repo),
             "source_repository": str(self.source),
             "remote": {"name": "origin", "url": "https://github.com/btmerr/agent-os-v1.git"}})
        self.assertEqual({key: attestation["fly_core"][key] for key in (
            "deployed_commit", "image_digest", "machine_id", "volume", "seeded_from")},
            {"deployed_commit": RELEASED, "image_digest": PREVIOUS, "machine_id": "e780",
             "volume": "vol_core", "seeded_from": "build_stamp"})
        self.assertEqual(self.fly.keys(), ["machines"])
        # A second bootstrap on the same image touches nothing.
        calls.clear()
        self.fly.calls.clear()
        deployer._bootstrap("btmerr/agent-os-v1", {"commit": RELEASED, "tree": TREE})
        self.assertEqual((calls, self.fly.calls), ([], []))

    def test_bootstrap_follows_a_release_made_by_another_path(self):
        self.fly, self.machines = FakeFly(), FakeMachines(self.clock)
        deployer = CoreReleaser(self.config, http=self.machines, build_stamp_path=self.stamp,
                                run=self.fly)
        calls = []
        deployer.git = mock.Mock(side_effect=lambda *args, cwd=None, check=True: (
            calls.append(args), subprocess.CompletedProcess([], 0, "", ""))[1])
        deployer._output = mock.Mock(side_effect=lambda *args, cwd=None: (
            "" if args[0] == "status" else CANDIDATE))
        deployer._bootstrap("btmerr/agent-os-v1", {"commit": CANDIDATE, "tree": TREE})
        self.assertIn(("reset", "--hard", CANDIDATE), calls)
        attestation = self.attestation()
        self.assertEqual(attestation["deployed_commit"], CANDIDATE)
        self.assertEqual(attestation["fly_core"]["deployed_commit"], CANDIDATE)

    def test_build_stamp_path_comes_from_the_image_environment(self):
        """The deploy child imports agentos from the deploy checkout, so the
        image names its stamp explicitly instead of a module-relative path."""
        import importlib
        from agentos import core_release
        with mock.patch.dict(os.environ, {core_release.BUILD_STAMP_VAR: str(self.stamp)}):
            reloaded = importlib.reload(core_release)
            self.assertEqual(reloaded.BUILD_STAMP, self.stamp)
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(core_release.BUILD_STAMP_VAR, None)
            reloaded = importlib.reload(core_release)
            self.assertTrue(str(reloaded.BUILD_STAMP).endswith("build-stamp.json"))

    def test_missing_build_stamp_refuses_to_release(self):
        deployer = self.releaser()
        self.stamp.unlink()
        with self.assertRaisesRegex(DeployError, "build stamp is unavailable"):
            deployer.observe()
        self.assertEqual(self.fly.calls, [])



class ReleaseDrainHoldsNewWorkTest(unittest.TestCase):
    """2026-11-14: operator and API work kept the core busy, so a gated
    release waited for its six-hour cap with tonight's fixes unreleased."""

    def test_only_running_jobs_hold_a_release(self):
        from agentos.storage import deploy_state
        conn = mock.Mock()
        conn.execute.return_value.fetchall.return_value = []
        with mock.patch.object(deploy_state, "observation", lambda root, read: read(conn, "w")), \
                mock.patch.object(deploy_state, "_jobs", return_value=[
                    ("queued-job", "queued", 0.0), ("running-job", "running", 0.0)]), \
                mock.patch("agentos.storage.worker_projects.pipeline_evidence", return_value=[]):
            self.assertEqual(deploy_state.busy(Path("/state")), ["running-job"])

    def test_release_draining_reads_the_gated_hold_and_never_fails_open_into_a_hold(self):
        from agentos import core_release
        with mock.patch.object(core_release, "release_drain", return_value={"active": True}):
            self.assertTrue(core_release.release_draining())
        with mock.patch.object(core_release, "release_drain", return_value={"active": False}):
            self.assertFalse(core_release.release_draining())
        with mock.patch.object(core_release, "release_drain", side_effect=OSError("unreadable")):
            self.assertFalse(core_release.release_draining())

    def test_a_draining_release_holds_automatic_merges_only(self):
        from agentos.storage import delivery_request
        service = mock.Mock(state_root=Path("/state"))
        with mock.patch("agentos.core_release.release_draining", return_value=True), \
                mock.patch.object(delivery_request, "_merge_once", return_value={"merged": True}) as once, \
                mock.patch.object(delivery_request, "_record_deferral") as deferral, \
                mock.patch("agentos.worker.startup_in_progress", return_value=None):
            held = delivery_request.merge(service, {"run_id": "r"}, delegated_by="x", automatic=True, wait=True)
            once.assert_not_called()
            self.assertEqual(held["reason"], "merge_busy")
            self.assertTrue(held["release_drain"])
            deferral.assert_called_once()
            arguments = [*deferral.call_args.args, *deferral.call_args.kwargs.values()]
            self.assertIn("r", arguments)
            self.assertIn("release_drain", arguments)
            explicit = delivery_request.merge(service, {"run_id": "r"}, delegated_by="x", automatic=False, wait=True)
            self.assertEqual(explicit, {"merged": True})
            deferral.assert_called_once()

    def test_a_draining_release_leaves_queued_jobs_unclaimed(self):
        import threading
        from agentos.storage.service_jobs import ServiceJobs
        jobs = ServiceJobs.__new__(ServiceJobs)
        jobs._launch_lock, jobs._closed = threading.Lock(), False
        jobs.service = mock.Mock(state_root=Path("/state"))
        jobs.graph = mock.Mock()
        jobs.store = mock.Mock()
        jobs.store.get.return_value = {"status": "queued", "kind": "plan_queued_idea", "version": 1}
        with mock.patch("agentos.core_release.release_draining", return_value=True):
            jobs.launch("job-1")
        jobs.store.claim.assert_not_called()


if __name__ == "__main__":
    unittest.main()
