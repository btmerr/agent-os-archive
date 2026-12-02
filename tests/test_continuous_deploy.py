"""Hermetic contract tests for continuous deployment."""

from __future__ import annotations

import collections
from contextlib import contextmanager, redirect_stderr, redirect_stdout
import fcntl
import importlib.util
import io
import json
import os
from pathlib import Path
import tomllib
import plistlib
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import time
import unittest
from unittest import mock

ROOT = Path(__file__).parents[1]
sys.path.insert(0, str(ROOT))

from agentos.deploy import (FLY_OFFLOAD_MODULES, DEPLOY_CHECKOUT_NAME,
                            DeployConfig, Deployer,
                            DeployError, FlyGateUnavailable, FlyGateReconciliationRequired,
                            FLY_CORE_CONFIG, FLY_CORE_REVISION_LABEL, drain_deferral,
                            DELIVERY_INTENT_WINDOW_SECONDS, DISK_FLOOR_BYTES,
                            deployment_transaction, FLY_GATE_FALLBACK_VAR, FLY_GATE_APP_VAR,
                            FLY_GATE_IMAGE_VAR, FLY_GATE_REGION_VAR,
                            GATE_SCRUBBED_ENV_VAR, GATE,
                            PORTLESS_SETTLING_SECONDS,
                            PortlessServeError, TS_IDENTITY, deploy_once)
from agentos.release_checks import SMOKE_CHECKS, landing_receipt_path, record_landing_receipt, record_landing_push
from tests.native_case import NativeCase, refuse_sqlite_graph


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


def load_test_gate():
    spec = importlib.util.spec_from_file_location("test_gate_tool",
                                                  ROOT / "tools/test_gate.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def load_installer():
    spec = importlib.util.spec_from_file_location(
        "installer", ROOT / "tools/install-continuous-deploy.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Process:
    pid = 222
    returncode = None

    def poll(self):
        return self.returncode

    def terminate(self):
        self.returncode = -15

    def kill(self):
        self.returncode = -9

    def wait(self, timeout=None):
        return self.returncode


class ExitingProcess(Process):
    def __init__(self, *, after_polls=1, returncode=17):
        self.returncode = None
        self._remaining = after_polls
        self._exit_code = returncode

    def poll(self):
        if self._remaining <= 0:
            self.returncode = self._exit_code
        else:
            self._remaining -= 1
        return self.returncode


class Response(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


class FakeClock:
    """Deterministic clock for health-proof tests: ``monotonic`` reads the
    current instant and the injected ``sleep`` advances it, so elapsed time is
    exact and no wall-clock waiting ever happens."""

    def __init__(self):
        self.now = 0.0
        self.sleeps = 0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps += 1
        self.now += seconds


def retry_attempt(state_root, mission_id=None):
    """One pipeline retry's release lock step (run_retry.release_excluded):
    "committed" when it ran, else its refusal code."""
    from agentos.errors import ServiceError
    from agentos.storage.run_retry import release_excluded
    try:
        with release_excluded(state_root, mission_id):
            return "committed"
    except ServiceError as exc:
        return exc.code


@contextmanager
def retry_in_flight(state_root, committed):
    """A retry holding the deploy lock shared; the release's first wait poll
    lets it commit (appends "retry committed") and let go."""
    holder = os.open(Path(state_root) / "continuous-deploy.lock", os.O_CREAT | os.O_RDWR, 0o600)
    fcntl.flock(holder, fcntl.LOCK_SH | fcntl.LOCK_NB)  # fail, never hang, on a regression

    def poll(seconds):
        if not committed:
            committed.append("retry committed")
            fcntl.flock(holder, fcntl.LOCK_UN)
    try:
        with mock.patch("agentos.deploy.time.sleep", poll):
            yield
    finally:
        os.close(holder)


def lock_wait_clock():
    """agentos.deploy's time module with a clock that moves only when the lock
    wait sleeps, so the real activation bound elapses without waiting."""
    now, polls = [0.0], []

    def sleep(seconds):
        polls.append(seconds)
        now[0] += seconds
    fake = SimpleNamespace(**{name: getattr(time, name) for name in dir(time) if not name.startswith("_")})
    fake.monotonic, fake.sleep = (lambda: now[0]), sleep
    return fake, polls


def candidate_expectations(**overrides):
    """An expectations payload as the candidate-side entrypoint prints it."""
    from agentos.engine_health import CANARY_MAX_AGE_SECONDS
    from agentos.graph import SCHEMA_VERSION
    payload = {
        "schema": "agentos.deploy-expectations.v1",
        "policy_digest": "sha256:" + "d" * 64,
        "graph_schema_version": SCHEMA_VERSION,
        "canary_max_age_seconds": CANARY_MAX_AGE_SECONDS,
    }
    payload.update(overrides)
    return payload


def committed_assurance_git(root, *args, floors=None):
    """Committed source over fixture refs; release code must parse, never import it."""
    if args[0] == "rev-parse":
        return args[-1].removesuffix("^{commit}").encode()
    if args[0] == "show":
        commit, path = args[1].split(":", 1)
        if path == "agentos/assurance_suite.py":
            floor = (floors or {}).get(commit, {"attack": 2})
            return f"raise RuntimeError('release source must not execute')\nFLOOR = {floor!r}\n".encode()
        if path == "agentos/routing_policy.json":
            return b"{}"
    raise AssertionError(args)


def expectations_run(payload, *, calls=None):
    """A fake ``subprocess.run`` answering the expectations entrypoint."""
    def run(argv, **kwargs):
        if calls is not None:
            calls.append((argv, kwargs))
        return subprocess.CompletedProcess(
            argv, 0, json.dumps(payload) + "\n", "")
    return run


def ready_payload(commit, tree, digest, version, *, observed_at=None):
    """A fully-attesting readiness payload for the health proof."""
    return {
        "status": "ready",
        "build": {
            "commit": commit, "tree": tree, "exact": True,
            "expected_match": True,
        },
        "policy": {"status": "ready", "digest": digest},
        "state": {
            "status": "ready", "compatible": True,
            "schema_version": version,
            "expected_schema_version": version,
        },
        "critical_dependencies": {
            "graph": "ready", "policy": "ready",
            "startup_canaries": "complete", "engine_canaries": "healthy",
        },
        "healthy_execution_engines": 1,
        "engine_canaries": [{
            "engine": "codex", "state": "healthy", "passed": True,
            "observed_at": time.time() if observed_at is None else observed_at,
            "latency_ms": 1,
        }],
        "latency_slo": "met",
        "elapsed_ms": 1,
    }





FLY_CORE_READINESS = "https://agentos-core.example.ts.net/api/v1/readiness"


class FakeFlyCore:
    """agentos-core's registry, its one Machine, and its tailnet readiness.

    Answers the release subprocesses (and the candidate gate) and records
    each with its kwargs. A failing child echoes the token it was handed, as
    real CLI diagnostics can, so any message that kept output would leak it.
    """

    PREVIOUS = "sha256:" + "1" * 64
    BUILT = "sha256:" + "2" * 64

    def __init__(self, *, machines=1, token="fly-release-token"):
        self.token = token
        self.calls = []
        self.machines = [{"id": f"e78{index}", "state": "started", "digest": self.PREVIOUS,
                          "volume": "vol_core"} for index in range(machines)]
        self.served = {self.PREVIOUS: "9" * 40}  # image digest -> stamped commit
        self.unready, self.failing, self.stale = set(), {}, False
        self.gate_passes, self.label, self.restored = True, None, None

    def __call__(self, argv, **kwargs):
        argv = list(argv)
        if "--verdict-path" in argv:
            self.calls.append(("gate", argv, kwargs))
            ContinuousDeployTests._write_green_gate_verdict(argv)
            if not self.gate_passes:
                path = Path(argv[argv.index("--verdict-path") + 1])
                path.write_text(json.dumps({**json.loads(path.read_text()), "passed": False,
                                            "failed_modules": ["test_alpha"]}))
            return subprocess.CompletedProcess(argv, 0 if self.gate_passes else 1)
        key = argv[1] if argv[0] == "fly" else argv[2]
        self.calls.append((key, argv, kwargs))
        stdout, machine = "", self.machines[0] if self.machines else None
        if key == "build":
            Path(argv[argv.index("--metadata-file") + 1]).write_text(
                json.dumps({"containerimage.digest": self.BUILT}))
            self.served[self.BUILT] = next(item.split("=", 1)[1] for item in argv
                                           if item.startswith("AGENTOS_BUILD_COMMIT="))
            self.label = argv[argv.index("--label") + 1].split("=", 1)[1]
        elif key == "imagetools":
            stdout = json.dumps({"config": {"Labels": {FLY_CORE_REVISION_LABEL: self.label}}})
        elif key == "machines":
            stdout = json.dumps([{
                "id": item["id"], "state": item["state"],
                "config": {"image": "registry.fly.io/agentos-core:deployment-x", "env": {"A": "1"},
                           "mounts": [{"volume": item["volume"], "path": "/data"}] if item["volume"] else []},
                "image_ref": {"registry": "registry.fly.io", "repository": "agentos-core",
                              "tag": "deployment-x", "digest": item["digest"]}}
                for item in self.machines])
        elif key == "deploy":  # applied even when it then fails: a partial update
            machine["digest"] = argv[argv.index("--image") + 1].split("@")[1]
        elif key == "machine":
            self.restored = json.loads(Path(argv[argv.index("--machine-config") + 1]).read_text())
            machine["digest"] = self.restored["image"].split("@")[1]
            machine["volume"] = self.restored["mounts"][0]["volume"]
        code = self.failing.get(key, 0)
        stderr = f"{key} failed with {kwargs['env'].get('FLY_API_TOKEN')}" if code else ""
        return subprocess.CompletedProcess(argv, code, stdout, stderr)

    def open(self, url, timeout=None):
        assert url == FLY_CORE_READINESS, url
        digest = self.machines[0]["digest"]
        if digest in self.unready:
            raise OSError(f"tailnet refused for {self.token}")
        # stale: a ready core that still serves the previous build
        commit = self.served[self.PREVIOUS] if self.stale else self.served.get(digest)
        return Response(json.dumps({"status": "ready", "build": {
            "commit": commit, "tree": "tree", "exact": True}}).encode())

    def keys(self):
        return [key for key, *_ in self.calls]


# The fixtures pin Deployer.port_owner; the lsof-path test calls the real one.
REAL_PORT_OWNER = Deployer.port_owner
# The fixtures pin the release plan; the plan tests call the real subprocess path.
REAL_CANDIDATE_GATE_SCOPE = Deployer._candidate_gate_scope
# The deploy cycle defers below DISK_FLOOR_BYTES of free state-root space;
# fixtures report ample space so the host's real disk never decides a cycle.
AMPLE_DISK_USAGE = collections.namedtuple("usage", "total used free")(
    100 * DISK_FLOOR_BYTES, 10 * DISK_FLOOR_BYTES, 90 * DISK_FLOOR_BYTES)


def patch_ample_disk(test):
    test.enterContext(mock.patch("agentos.deploy.shutil.disk_usage", return_value=AMPLE_DISK_USAGE))


class ContinuousDeployTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(mock.patch("agentos.assurance_suite._git", side_effect=committed_assurance_git))
        # Ordinary deploy fixtures must not depend on the host running this
        # suite. Load-deferral tests supply their own explicit observations.
        self.enterContext(mock.patch("agentos.deploy.os.getloadavg", return_value=(0.0, 0.0, 0.0)))
        # Ample free disk by default; the low-disk test patches its own value.
        patch_ample_disk(self)
        # A live serve by default: whether this host has a :4747 listener must
        # not decide a deferred cycle's respawn. Dead-serve tests override it.
        self.enterContext(mock.patch.object(Deployer, "port_owner", return_value=4242))
        # The release plan is a subprocess in the candidate worktree; ordinary
        # fixtures supply the plan. The plan tests restore REAL_CANDIDATE_GATE_SCOPE.
        self.enterContext(mock.patch.object(Deployer, "_candidate_gate_scope",
                                            return_value={"kind": "focused", "reason": "fixture",
                                                          "base_commit": "a" * 40, "modules": []}))
        self.enterContext(mock.patch("agentos.release_checks.environment_identity",
                                    return_value="test-environment"))
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name).resolve()
        self.state = root / "state"
        self.state.mkdir()
        self.repo = self.state / DEPLOY_CHECKOUT_NAME
        self.repo.mkdir()
        self.python = Path("/usr/bin/python3")
        self.config = DeployConfig(self.repo, self.python, self.state)
        self.source = root / "source"
        self.source.mkdir()
        self.config.deployment_file.write_text(json.dumps({
            "schema": 1,
            "deployed_commit": "a" * 40,
            "checkout": str(self.repo),
            "source_repository": str(self.source),
            "git_common_dir": str(root / "common"),
            "remote": {"name": "origin", "url": "repo-url"},
        }))

    def tearDown(self):
        self.temp.cleanup()

    def _stub_candidate_worktree(
        self, deployer, candidate, *, events=None,
    ):
        def fake_git(*args, **_kwargs):
            if args[:3] == ("worktree", "add", "--quiet"):
                Path(args[-2]).mkdir(parents=True)
            elif args[:3] == ("worktree", "remove", "--force"):
                Path(args[-1]).rmdir()
            return subprocess.CompletedProcess([], 0, "", "")

        def output(*args, **_kwargs):
            if events is not None:
                events.append(("inspect", args[0]))
            if args[0] == "status":
                return ""
            if args[0] == "show":
                return "tree"
            return candidate

        deployer.git = mock.Mock(side_effect=fake_git)
        deployer._output = mock.Mock(side_effect=output)

    def _observe_once_still_red(self, deployer):
        """Run one observe() cycle with the fast path disabled, asserting
        the rerun it drives stays red."""
        with mock.patch(
                "agentos.deploy.policy_mod.fast_path_enabled",
                return_value=False):
            with self.assertRaisesRegex(DeployError, "still red"):
                deployer.observe()

    @staticmethod
    def _write_green_gate_verdict(argv):
        path = Path(argv[argv.index("--verdict-path") + 1])
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({
            "schema": "agentos.gate-verdict.v1", "passed": True,
            "complete": True, "fly_reconciliation_complete": True,
            "failed_modules": [], "wedged_modules": [],
            "failing_tests": [], "failures": [], "shard_status": [],
        }))

    def test_discard_candidate_stage_removes_what_gate_candidate_stages(self):
        """The discard path must match gate_candidate's actual naming.

        gate_candidate stages `<sha12>-<mkdtemp suffix>`; the original
        discard targeted `deploy-candidates/<full sha>` — a silent no-op
        that let candidates accumulate (12 dirs / 522 MB, 2026-08-11).
        Both the current shape and the legacy bare-sha shape must go."""
        candidate = "c" * 40
        parent = self.state / "deploy-candidates"
        staged = parent / (candidate[:12] + "-abc123")
        legacy = parent / candidate
        for directory in (staged, legacy):
            directory.mkdir(parents=True)
            (directory / "marker").write_text("stage")
        evidence = self.state / "verification-evidence" / "deploy"
        evidence.mkdir(parents=True)
        receipt = evidence / f"{candidate}.json"
        receipt.write_text("{}")

        def stub_run(argv, **kwargs):
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

        Deployer(self.config, run=stub_run).discard_candidate_stage(candidate)

        self.assertFalse(staged.exists())
        self.assertFalse(legacy.exists())
        self.assertTrue(receipt.exists())

    def test_sweep_stale_candidates_keeps_only_the_newest_stages(self):
        parent = self.state / "deploy-candidates"
        parent.mkdir(parents=True)
        stages = []
        for index in range(4):
            stage = parent / f"stage{index}-x"
            stage.mkdir()
            os.utime(stage, (1000 + index, 1000 + index))
            stages.append(stage)

        def stub_run(argv, **kwargs):
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

        removed = Deployer(self.config, run=stub_run).sweep_stale_candidates()

        self.assertEqual(sorted(removed), ["stage0-x", "stage1-x"])
        self.assertFalse(stages[0].exists())
        self.assertFalse(stages[1].exists())
        self.assertTrue(stages[2].exists())
        self.assertTrue(stages[3].exists())

    def test_github_ci_and_linux_functional_seam_are_retired(self):
        self.assertFalse((ROOT / ".github/workflows/ci.yml").exists())
        self.assertFalse(
            (ROOT / "tests/ci_bootstrap/sitecustomize.py").exists())
        self.assertNotIn(
            "AGENTOS_CI_FUNCTIONAL_ONLY",
            (ROOT / "tools/test_gate.py").read_text(),
        )
        self.assertNotIn(
            "FunctionalVerificationRunner",
            (ROOT / "tests/support.py").read_text(),
        )

    def _timed_fake_deploy(self, failure=None, reused=False):
        clock = FakeClock()
        deployer = Deployer(self.config, monotonic=clock.monotonic)
        candidate = "b" * 40
        self._stub_candidate_worktree(deployer, candidate)
        deployer.validate_checkout = lambda: "a" * 40
        def fetch():
            clock.sleep(100)  # before admission; must not enter candidate elapsed
            return candidate
        deployer.fetch_candidate = fetch
        deployer._candidate_failure = lambda value: None
        deployer._record_candidate_failure = mock.Mock()
        deployer.active_planning_jobs = lambda: 0
        nested = {"relationship": "concurrent_groups_do_not_sum",
                  "groups": [{"elapsed_seconds": 8}, {"elapsed_seconds": 9}]}
        historical = {"binding": {"head_commit": candidate},
                      "result": {"passed": True, "duration_seconds": 10},
                      "worker_timing": nested}
        def cached(value):
            clock.sleep(1)
            return historical if reused else None
        deployer._cached_gate_receipt = cached
        def preparation(*args):
            clock.sleep(2)
            if failure == 'preparation':
                raise DeployError('preparation failed')
            return {"kind": "focused", "reason": "fixture", "base_commit": "a" * 40, "modules": []}
        deployer._candidate_gate_scope = preparation
        def run(argv, **kwargs):
            clock.sleep(10)
            self._write_green_gate_verdict(argv)
            path = Path(argv[argv.index('--verdict-path') + 1])
            verdict = json.loads(path.read_text())
            verdict['timing'] = nested
            if failure == 'gate':
                verdict['passed'] = False
                verdict['wedged_modules'] = ['test_disposable']
            path.write_text(json.dumps(verdict))
            return subprocess.CompletedProcess(argv, 1 if failure == 'gate' else 0)
        deployer._run = run
        def cleanup(*args, **kwargs):
            clock.sleep(1)
            if failure == 'cleanup':
                raise DeployError('cleanup failed')
        deployer._reclaim_worktree = cleanup
        def owner():
            clock.sleep(1)
            return 111
        deployer.port_owner = owner
        deployer.service_environment = lambda: {}
        deployer.stop_owner = lambda pid: clock.sleep(1)
        deployer.start_service = lambda: Process()
        def prove(process):
            clock.sleep(5)
            if failure == 'activation':
                raise DeployError('readiness failed')
            return {'commit': candidate}
        deployer.prove = prove
        deployer.terminate_candidate = lambda process: None
        deployer.record = lambda value: None
        deployer.discard_candidate_stage = lambda value: None
        deployer.record_deploy_receipts = lambda *args: {}
        def drain(*args, **kwargs):
            if kwargs['timeout_seconds']:
                clock.sleep(4)
            return {'drained': True, 'mission_ids': []}
        return deployer, clock, drain, nested

    def test_complete_candidate_latency_sample_and_historical_reuse(self):
        for reused in (False, True):
            deployer, clock, drain, nested = self._timed_fake_deploy(reused=reused)
            with mock.patch('agentos.deploy.await_verifying_reviewing_drain', drain):
                result = deployer.observe()
            timing = result['deployment_timing']
            self.assertTrue(timing['complete'])
            self.assertIsNone(timing['pre_admission_queue_wait_seconds'])
            expected = 12 if reused else 25
            self.assertEqual(timing['admission_to_healthy_activation_seconds'], expected)
            self.assertEqual(sum(timing['phases_seconds'].values()), expected)
            self.assertEqual(timing['phases_seconds']['drain_wait'], 4)
            self.assertEqual(timing['phases_seconds']['activation'], 6)
            self.assertEqual(timing['gate_execution'], 'historical_receipt' if reused else 'fresh')
            if reused:
                self.assertNotIn('gate_execution', timing['phases_seconds'])
                self.assertEqual(timing['worker_relationship'],
                                 'historical_execution_outside_current_elapsed')
            else:
                self.assertEqual(timing['phases_seconds'], {
                    'unattributed_driver_overhead': 2, 'scope_selection': 2, 'gate_execution': 10,
                    'gate_cleanup': 1, 'retry_wait': 0, 'drain_wait': 4, 'activation': 6})
                path = self.state / 'verification-evidence/deploy' / (('b' * 40) + '.json')
                receipt = json.loads(path.read_text())
                self.assertEqual(receipt['worker_timing'], nested)
                self.assertEqual(receipt['deployment_timing'], timing)

    def test_failed_candidate_phases_retain_partial_timing(self):
        for failure in ('preparation', 'gate', 'cleanup', 'activation'):
            deployer, clock, drain, _ = self._timed_fake_deploy(failure)
            with mock.patch('agentos.deploy.await_verifying_reviewing_drain', drain):
                with self.assertRaises(DeployError) as raised:
                    deployer.observe()
            timing = raised.exception.deployment_timing
            self.assertFalse(timing['complete'])
            self.assertIsNone(timing['admission_to_healthy_activation_seconds'])
            self.assertEqual(sum(timing['phases_seconds'].values()),
                             timing['observed_elapsed_seconds'])
            path = self.state / 'verification-evidence/deploy' / (('b' * 40) + '.timing.json')
            self.assertEqual(json.loads(path.read_text())['outcome'], 'failed')
            if failure != 'gate':
                self.assertEqual(timing['failed_phase'], {
                    'preparation': 'scope_selection', 'cleanup': 'gate_cleanup',
                    'activation': 'activation'}[failure])

    def test_retries_run_beside_the_local_gate_and_are_refused_during_activation(self):
        # 2026-11-18: the release held the deploy lock for its whole gate, so
        # Build 01M7PC0P05's retry was refused for 2.5 hours.
        deployer, clock, drain, _ = self._timed_fake_deploy()
        attempts, gate, stop = {}, deployer._run, deployer.stop_owner

        def run(argv, **kwargs):
            attempts["candidate_gate"] = retry_attempt(self.state)
            return gate(argv, **kwargs)

        def stop_owner(pid):
            attempts["activation"] = retry_attempt(self.state)
            return stop(pid)
        deployer._run, deployer.stop_owner = run, stop_owner
        with deployment_transaction(self.config), \
                mock.patch('agentos.deploy.await_verifying_reviewing_drain', drain):
            result = deployer.observe()
        self.assertEqual(result['status'], 'deployed')
        self.assertEqual(attempts, {"candidate_gate": "committed",
                                    "activation": "retry_pipeline.core_release_pending"})
        self.assertEqual(retry_attempt(self.state), "committed", "the lock is shared again after the tick")

    def test_local_activation_waits_for_an_in_flight_retry_to_commit(self):
        deployer, clock, drain, _ = self._timed_fake_deploy()
        events, stop = [], deployer.stop_owner
        deployer.stop_owner = lambda pid: (events.append("stop_owner"), stop(pid))
        with deployment_transaction(self.config), retry_in_flight(self.state, events), \
                mock.patch('agentos.deploy.await_verifying_reviewing_drain', drain):
            result = deployer.observe()
        self.assertEqual(result['status'], 'deployed')
        self.assertEqual(events, ["retry committed", "stop_owner"])

    def test_local_activation_defers_when_a_retry_outlasts_the_bound(self):
        from agentos import deploy as deploy_mod
        deployer, clock, drain, _ = self._timed_fake_deploy()
        deployer.stop_owner = mock.Mock()
        deployer.start_service = mock.Mock()
        fake_time, polls = lock_wait_clock()
        holder = os.open(self.config.transaction_lock, os.O_CREAT | os.O_RDWR, 0o600)
        self.addCleanup(os.close, holder)
        fcntl.flock(holder, fcntl.LOCK_SH | fcntl.LOCK_NB)  # fail, never hang, on a regression
        with deployment_transaction(self.config), mock.patch('agentos.deploy.time', fake_time), \
                mock.patch('agentos.deploy.await_verifying_reviewing_drain', drain):
            result = deployer.observe()
        result.pop('deployment_timing', None)
        self.assertEqual(result, {'status': 'deferred', 'reason': 'pipeline_retry_running', 'commit': 'b' * 40})
        self.assertEqual(sum(polls), deploy_mod.ACTIVATION_LOCK_WAIT_SECONDS)
        self.assertEqual(deploy_mod.ACTIVATION_LOCK_WAIT_SECONDS, 900.0)
        deployer.stop_owner.assert_not_called()
        deployer.start_service.assert_not_called()

    def _migrating_deploy(self, migration, *, native=True):
        """One timed fake deploy that records the order of the steps around
        activation; `migration` answers the candidate's schema step."""
        deployer, clock, drain, _ = self._timed_fake_deploy()
        events, calls = [], []
        gate = deployer._run
        def run(argv, **kwargs):
            if "agentos.storage.deploy_state" not in argv:
                events.append("gate")
                return gate(argv, **kwargs)
            events.append("migration")
            calls.append((argv, kwargs))
            return migration(argv, **kwargs)
        deployer._run = run
        stop = deployer.stop_owner
        deployer.stop_owner = lambda pid: (events.append("stop_owner"), stop(pid))
        deployer.start_service = mock.Mock(side_effect=lambda: (events.append("start_service"), Process())[1])
        def ordered_drain(*args, **kwargs):
            events.append(f"drain:{kwargs['timeout_seconds']}")
            return drain(*args, **kwargs)
        env = {key: value for key, value in os.environ.items() if key != "AGENTOS_POSTGRES_CONFIG"}
        if native:
            env["AGENTOS_POSTGRES_CONFIG"] = str(self.state / "postgres.json")
        env["AGENTOS_UNRELATED_SETTING"] = "stripped"
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch("agentos.deploy.await_verifying_reviewing_drain", ordered_drain):
            result = deployer.observe()
        return result, events, calls, deployer

    @staticmethod
    def _migrated(argv, **kwargs):
        return subprocess.CompletedProcess(argv, 0, json.dumps({
            "schema": "agentos.deploy-migration.v1", "versions": [29, 30, 31]}) + "\n", "")

    def test_native_schema_migration_runs_after_the_gate_and_right_before_stop_owner(self):
        result, events, calls, deployer = self._migrating_deploy(self._migrated)
        self.assertEqual(result["status"], "deployed")
        self.assertEqual(events, ["gate", "drain:300.0", "migration", "drain:0.0", "stop_owner", "start_service"])
        (argv, kwargs), = calls
        self.assertEqual(argv, [str(self.python), "-B", "-m", "agentos.storage.deploy_state",
                                "--state-root", str(self.state)])
        # The candidate's own code runs it, from a stage of the exact commit.
        worktree = Path(kwargs["cwd"])
        self.assertEqual(worktree.parent, self.state / "deploy-candidates")
        self.assertTrue(worktree.name.startswith("b" * 12 + "-"))
        deployer.git.assert_any_call("worktree", "add", "--quiet", "--detach", str(worktree), "b" * 40)
        self.assertEqual({key for key in kwargs["env"] if key.startswith("AGENTOS_")}, {"AGENTOS_POSTGRES_CONFIG"})
        self.assertEqual(kwargs["timeout"], 600.0)
        self.assertIn("schema_migration", result["deployment_timing"]["phases_seconds"])
        self.assertEqual(deployer._migrated_schema_versions, [29, 30, 31])

    def test_schema_migration_retains_reported_versions_and_returns_none_on_success(self):
        _, _, _, deployer = self._migrating_deploy(self._migrated)
        with mock.patch.dict(os.environ, {"AGENTOS_POSTGRES_CONFIG": str(self.state / "postgres.json")}):
            self.assertIsNone(deployer.migrate_candidate_schema("b" * 40))
        self.assertEqual(deployer._migrated_schema_versions, [29, 30, 31])

    def test_failed_schema_migration_defers_and_leaves_the_old_serve_running(self):
        secret = "postgresql://aos_admin:hunter2@localhost/agentos"
        def refused(argv, **kwargs):
            return subprocess.CompletedProcess(argv, 1, json.dumps({
                "schema": "agentos.deploy-migration.v1", "error": "LockNotAvailable",
                "sqlstate": "55P03"}) + "\n", f"connection {secret} failed")
        def timed_out(argv, **kwargs):
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"], output=secret)
        def crashed(argv, **kwargs):
            return subprocess.CompletedProcess(argv, 1, secret, "Traceback " + secret)
        for migration, detail in (
                (refused, {"exit_code": 1, "error": "LockNotAvailable", "sqlstate": "55P03"}),
                (timed_out, {"error": "TimeoutExpired"}),
                (crashed, {"exit_code": 1, "error": None, "sqlstate": None})):
            with self.subTest(migration=migration.__name__):
                result, events, _, deployer = self._migrating_deploy(migration)
                result.pop("deployment_timing")
                self.assertEqual(result, {"status": "deferred", "reason": "schema_migration_failed",
                                          "commit": "b" * 40, "detail": detail, "retry": "next_cycle"})
                self.assertEqual(events, ["gate", "drain:300.0", "migration"])
                deployer.start_service.assert_not_called()
                self.assertNotIn("hunter2", json.dumps(result))
                self.assertEqual(deployer._migrated_schema_versions, [])

    def test_sqlite_deployment_skips_the_schema_migration(self):
        result, events, calls, deployer = self._migrating_deploy(self._migrated, native=False)
        self.assertEqual(result["status"], "deployed")
        self.assertEqual(events, ["gate", "drain:300.0", "drain:0.0", "stop_owner", "start_service"])
        self.assertEqual(calls, [])
        self.assertEqual(sum(call.args[:2] == ("worktree", "add") for call in deployer.git.call_args_list), 1)
        deployer._migrated_schema_versions = [29, 30, 31]
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertIsNone(deployer.migrate_candidate_schema("b" * 40))
        self.assertEqual(deployer._migrated_schema_versions, [], "a skipped step clears prior reports")
        self.assertEqual(calls, [])
        self.assertEqual(sum(call.args[:2] == ("worktree", "add") for call in deployer.git.call_args_list), 1)

    def test_driver_state_reads_accept_a_newer_native_schema(self):
        """2026-10-10 deadlock: an old driver could not read the database
        its candidate had migrated, so it never deployed the new code."""
        from agentos.storage import deploy_state
        opened = []
        def open_graph(root, **kwargs):
            opened.append(kwargs)
            raise RuntimeError("stop after the open")
        with mock.patch("agentos.storage.deploy_state.open_graph", open_graph):
            with self.assertRaises(DeployError):
                deploy_state.planning(self.state)
            deploy_state.draining(self.state)
        self.assertEqual(opened, [{"newer_schema": True}, {"newer_schema": True}])

    def test_manual_migration_reads_the_state_roots_own_config(self):
        """A host without continuous deploy migrates from ROOT/postgres.json;
        the driver's explicit configuration still wins, and either is resolved
        before psycopg is imported."""
        from agentos.storage import deploy_state
        marker = self.state / "postgres.json"
        marker.write_text("{}")
        explicit = str(self.state / "driver.json")
        environment = {key: value for key, value in os.environ.items() if key != "AGENTOS_POSTGRES_CONFIG"}
        self.enterContext(mock.patch.dict(sys.modules, {"psycopg": None}))
        for env, selected in ((environment, str(marker)),
                              ({**environment, "AGENTOS_POSTGRES_CONFIG": explicit}, explicit)):
            with self.subTest(selected=selected), mock.patch.dict(os.environ, env, clear=True), \
                    mock.patch("agentos.storage.runtime.read_config", return_value={}) as read:
                with self.assertRaises(ImportError):
                    deploy_state.migrate(self.state)
                read.assert_called_once_with(selected)

    def test_manual_migration_without_any_config_names_the_missing_config(self):
        from agentos.storage import deploy_state
        environment = {key: value for key, value in os.environ.items() if key != "AGENTOS_POSTGRES_CONFIG"}
        self.enterContext(mock.patch.dict(sys.modules, {"psycopg": None}))
        stdout = io.StringIO()
        with mock.patch.dict(os.environ, environment, clear=True), redirect_stdout(stdout):
            self.assertEqual(deploy_state.main(["--state-root", str(self.state)]), 1)
        lines = stdout.getvalue().splitlines()
        self.assertEqual(len(lines), 1)
        self.assertEqual(json.loads(lines[0]), {"schema": "agentos.deploy-migration.v1",
                                                "error": "storage.runtime_config_missing", "sqlstate": None})

    def test_record_failure_after_readiness_never_claims_healthy_activation(self):
        deployer, clock, drain, _ = self._timed_fake_deploy()
        original = RuntimeError('record failed after readiness')
        deployer.record = mock.Mock(side_effect=original)
        deployer.terminate_candidate = mock.Mock()
        with mock.patch('agentos.deploy.await_verifying_reviewing_drain', drain):
            with self.assertRaises(DeployError) as raised:
                deployer.observe()
        self.assertIs(raised.exception.__cause__, original)
        self.assertIn('rollback restored', str(raised.exception))
        deployer.terminate_candidate.assert_called_once()
        timing = raised.exception.deployment_timing
        self.assertEqual(timing['outcome'], 'failed')
        self.assertFalse(timing['complete'])
        self.assertIsNone(timing['admission_to_healthy_activation_seconds'])
        self.assertEqual(sum(timing['phases_seconds'].values()), timing['observed_elapsed_seconds'])
        path = self.state / 'verification-evidence/deploy' / (('b' * 40) + '.timing.json')
        self.assertEqual(json.loads(path.read_text()), timing)

    def test_foreign_exception_rejecting_attributes_retains_cause_and_timing(self):
        class FrozenFailure(Exception):
            def __setattr__(self, name, value):
                if not hasattr(self, name):
                    raise TypeError('foreign exception rejects new attributes')
                super().__setattr__(name, value)
        for stage in ('preparation', 'record'):
            with self.subTest(stage=stage):
                deployer, clock, drain, _ = self._timed_fake_deploy()
                original = FrozenFailure(stage)
                operation = '_candidate_gate_scope' if stage == 'preparation' else 'record'
                setattr(deployer, operation, mock.Mock(side_effect=original))
                deployer.terminate_candidate = mock.Mock()
                with mock.patch('agentos.deploy.await_verifying_reviewing_drain', drain):
                    with self.assertRaises((FrozenFailure, DeployError)) as raised:
                        deployer.observe()
                if stage == 'preparation':
                    self.assertIs(raised.exception, original)
                    deployer.terminate_candidate.assert_not_called()
                else:
                    self.assertIs(raised.exception.__cause__, original)
                    self.assertIn('rollback restored', str(raised.exception))
                    deployer.terminate_candidate.assert_called_once()
                self.assertNotIn('deployment_timing', original.__dict__)
                path = self.state / 'verification-evidence/deploy' / (('b' * 40) + '.timing.json')
                timing = json.loads(path.read_text())
                self.assertEqual(timing['outcome'], 'failed')
                self.assertFalse(timing['complete'])
                self.assertIsNone(timing['admission_to_healthy_activation_seconds'])

    def test_candidate_gate_uses_configured_python_inside_worktree(self):
        clock = FakeClock()
        deployer = Deployer(self.config, monotonic=clock.monotonic)
        def fake_git(*args, **_kwargs):
            if args[:3] == ("worktree", "add", "--quiet"):
                Path(args[-2]).mkdir(parents=True)
            elif args[:3] == ("worktree", "remove", "--force"):
                Path(args[-1]).rmdir()
            return subprocess.CompletedProcess([], 0, "", "")
        deployer.git = mock.Mock(side_effect=fake_git)
        def output(*args, **_kwargs):
            if args[0] == "status":
                return ""
            if args[0] == "show":
                return "tree"
            return "abc"
        deployer._output = mock.Mock(side_effect=output)
        def green_gate(argv, **_kwargs):
            clock.sleep(0.125)
            self._write_green_gate_verdict(argv)
            return subprocess.CompletedProcess([], 0, "green", "")
        deployer._run = mock.Mock(side_effect=green_gate)

        receipt = deployer.gate_candidate("abc")
        call = deployer._run.call_args
        verdict_path = (
            self.state / "verification-evidence" / "deploy"
            / "abc.verdict.json"
        )
        self.assertEqual(
            call.args[0], [
                str(self.python), "-B", *GATE,
                "--verdict-path", str(verdict_path),
            ])
        self.assertIn("deploy-candidates", call.kwargs["cwd"])
        self.assertNotIn("timeout", call.kwargs)
        self.assertIs(call.kwargs["capture_output"], False)
        self.assertEqual(
            call.kwargs["env"]["PYTHONDONTWRITEBYTECODE"], "1")
        self.assertEqual(call.kwargs["env"][GATE_SCRUBBED_ENV_VAR], "1")
        self.assertFalse(any(
            name.startswith("AGENTOS_") and name != GATE_SCRUBBED_ENV_VAR
            for name in call.kwargs["env"]))
        self.assertEqual(receipt["schema"], "agentos.deploy-gate-receipt.v1")
        from agentos.brain_gate import receipt_diagnostics_binding
        self.assertEqual(receipt["diagnostics_binding"], receipt_diagnostics_binding(
            str(self.repo), "abc", json.loads(verdict_path.read_text())))
        self.assertEqual(receipt["binding"], {
            "head_commit": "abc",
            "tree": "tree",
            "command": [str(self.python), "-B", *GATE],
            "environment": "test-environment",
        })
        self.assertEqual(receipt["result"], {
            "passed": True, "exit_code": 0, "duration_seconds": 0.125,
            "failed_modules": [], "wedged_modules": [],
            "failing_tests": [], "failure_output": [], "shard_execution_sources": [],
            "infrastructure_blockers": [], "shard_counts": {"fly": 0, "mac_local": 0, "fallback": 0},
            "executed_checks": [], "deferred_checks": [],
            "gate_scope": {"kind": "focused", "reason": "fixture", "base_commit": "a" * 40, "modules": []},
        })
        status_calls = [
            call.args for call in deployer._output.call_args_list
            if call.args and call.args[0] == "status"
        ]
        self.assertEqual(len(status_calls), 2)
        self.assertTrue(all(
            "--ignored=matching" not in args for args in status_calls))
        self.assertNotIn(
            "VerificationRunner", (ROOT / "agentos/deploy.py").read_text())


    def test_missing_focused_proof_never_runs_a_gate(self):
        deployer = Deployer(self.config)
        self._stub_candidate_worktree(deployer, "b" * 40)
        deployer._candidate_gate_scope = mock.Mock(return_value={
            "kind": "blocked", "reason": "focused_proof_missing", "missing": ["unknown.py"]})
        deployer._run = mock.Mock()
        with self.assertRaisesRegex(DeployError, "unknown.py"):
            deployer.gate_candidate("b" * 40)
        deployer._run.assert_not_called()

    # -- the release plan is the candidate's own (2026-10-12 declaration gap) --

    def _planning_deployer(self, candidate, plan):
        """A driver whose candidate's ``tools/release_gate.py --plan`` answers
        ``plan`` (a CompletedProcess factory) and whose gate is green."""
        deployer = Deployer(self.config)
        self._stub_candidate_worktree(deployer, candidate)
        deployer._candidate_gate_scope = REAL_CANDIDATE_GATE_SCOPE.__get__(deployer)
        deployer._prepare_fly_gate = mock.Mock(side_effect=AssertionError("focused gate stays local"))
        calls = []

        def run(argv, **kwargs):
            calls.append((list(argv), kwargs))
            if "--plan" in argv:
                return plan(argv)
            self._write_green_gate_verdict(argv)
            return subprocess.CompletedProcess(argv, 0, "green", "")

        deployer._run = mock.Mock(side_effect=run)
        return deployer, calls

    @staticmethod
    def _plan_output(argv, commit, scope, *, schema="agentos.release-plan.v1"):
        plan = {"schema": schema, "commit": commit, "declarations_commit": commit,
                "base_commit": argv[argv.index("--base") + 1], "scope": scope}
        return subprocess.CompletedProcess(argv, 0, "noise\n" + json.dumps(plan) + "\n", "")

    def test_host_proof_modules_join_the_focused_gate_scope(self):
        """A Mac-only host proof is proved by the gate only if the gate runs it."""
        candidate = "b" * 40
        scope = {"kind": "focused", "reason": "declared_behavior_checks", "base_commit": "a" * 40,
                 "modules": ["test_routing_ledger"]}
        deployer, calls = self._planning_deployer(
            candidate, lambda argv: self._plan_output(argv, candidate, scope))
        receipt = deployer.evaluate_candidate_gate(candidate, extra_modules=["test_recovery", "test_routing_ledger"])
        gate_argv = calls[1][0]
        modules = [gate_argv[index + 1] for index, arg in enumerate(gate_argv) if arg == "--gate-module"]
        self.assertEqual(modules, ["test_routing_ledger", "test_recovery"])
        self.assertEqual(receipt["result"]["gate_scope"]["host_proof_modules"],
                         ["test_recovery", "test_routing_ledger"])

    def test_a_merge_gate_scopes_its_plan_against_the_main_it_composes_onto(self):
        # 2026-11-22: merge gates planned against the deployed checkout, so
        # each one re-ran every module changed since the last release (about
        # 100 modules while releases waited). A merge passes the main it
        # composes onto; the candidate must descend from it.
        candidate, main = "b" * 40, "c" * 40
        scope = {"kind": "focused", "reason": "declared_behavior_checks", "base_commit": main,
                 "modules": ["test_routing_ledger"]}
        deployer, calls = self._planning_deployer(
            candidate, lambda argv: self._plan_output(argv, candidate, scope))
        receipt = deployer.evaluate_candidate_gate(candidate, scope_base=main)
        plan_argv = calls[0][0]
        self.assertEqual(plan_argv[plan_argv.index("--base") + 1], main)
        self.assertIn(mock.call("merge-base", "--is-ancestor", main, candidate),
                      deployer._output.call_args_list)
        self.assertTrue(receipt["result"]["passed"])

    def test_a_scope_base_the_candidate_does_not_descend_from_keeps_the_deployed_base(self):
        candidate, stranger = "b" * 40, "d" * 40
        scope = {"kind": "focused", "reason": "declared_behavior_checks", "base_commit": candidate,
                 "modules": ["test_routing_ledger"]}
        deployer, calls = self._planning_deployer(
            candidate, lambda argv: self._plan_output(argv, candidate, scope))
        stubbed = deployer._output.side_effect

        def output(*args, **kwargs):
            if args[:2] == ("merge-base", "--is-ancestor"):
                raise DeployError("git merge-base --is-ancestor failed: not an ancestor")
            return stubbed(*args, **kwargs)
        deployer._output.side_effect = output
        deployer.evaluate_candidate_gate(candidate, scope_base=stranger)
        plan_argv = calls[0][0]
        self.assertEqual(plan_argv[plan_argv.index("--base") + 1], candidate,
                         "falls back to the deployed checkout's HEAD")

    def test_candidate_declaring_proof_for_its_new_file_is_judged_by_its_own_plan(self):
        """ea71479b added agentos/rate_card.json with a SUPPORT_CHECKS entry;
        the running driver's declarations did not know the file and blocked
        it. The plan now runs in the candidate, so its declaration counts."""
        candidate = "b" * 40
        scope = {"kind": "focused", "reason": "declared_behavior_checks", "base_commit": "a" * 40,
                 "modules": ["test_routing_ledger", "test_structure_ratchet"]}
        deployer, calls = self._planning_deployer(
            candidate, lambda argv: self._plan_output(argv, candidate, scope))
        with mock.patch.dict(os.environ, {"FLY_API_TOKEN": "ambient", "AGENTOS_X": "1"}):
            receipt = deployer.gate_candidate(candidate)
        plan_argv, plan_kwargs = calls[0]
        worktree = plan_kwargs["cwd"]
        self.assertEqual(plan_argv, [str(self.python), "-B", *GATE, "--plan", "--base", candidate])
        self.assertTrue(worktree.startswith(str(self.state / "deploy-candidates")), worktree)
        self.assertEqual(plan_kwargs["capture_output"], True)
        self.assertNotIn("FLY_API_TOKEN", plan_kwargs["env"])
        self.assertNotIn("AGENTOS_X", plan_kwargs["env"])
        self.assertEqual(calls[1][1]["cwd"], worktree, "the gate runs in the same candidate worktree")
        self.assertEqual(calls[1][0][:5], [str(self.python), "-B", *GATE, "--gate-module", "test_routing_ledger"])
        self.assertTrue(receipt["result"]["passed"])
        self.assertEqual(receipt["result"]["gate_scope"], {**scope, "declarations_commit": candidate},
                         "the receipt names whose declarations judged the candidate")
        self.assertNotIn("VerificationRunner", (ROOT / "agentos/deploy.py").read_text())
        self.assertNotIn("from .release_checks import candidate_scope",
                         (ROOT / "agentos/deploy.py").read_text(),
                         "the driver never judges a candidate with its own declarations")

    def test_candidate_lacking_a_declaration_is_blocked_by_its_own_plan(self):
        candidate = "b" * 40
        scope = {"kind": "blocked", "reason": "focused_proof_missing",
                 "missing": ["agentos/rate_card.json"], "remedy": "declare it"}
        deployer, calls = self._planning_deployer(
            candidate, lambda argv: self._plan_output(argv, candidate, scope))
        with self.assertRaisesRegex(DeployError, "required release proof missing") as caught:
            deployer.gate_candidate(candidate)
        self.assertIn('"focused_proof_missing"', str(caught.exception))
        self.assertIn("agentos/rate_card.json", str(caught.exception))
        self.assertIn(f'"declarations_commit": "{candidate}"', str(caught.exception))
        self.assertEqual(len(calls), 1, "no gate runs for a blocked plan")

    def test_unreadable_candidate_plan_blocks_and_never_falls_back_to_the_driver(self):
        candidate = "b" * 40
        focused = {"kind": "focused", "reason": "x", "base_commit": "a" * 40, "modules": ["test_a"]}
        cases = {
            "entry point missing": lambda argv: subprocess.CompletedProcess(
                argv, 2, "", "release_gate.py: error: unrecognized arguments: --plan"),
            "process failure": lambda argv: (_ for _ in ()).throw(OSError("python missing")),
            "timeout": lambda argv: (_ for _ in ()).throw(subprocess.TimeoutExpired(argv, 300)),
            "not json": lambda argv: subprocess.CompletedProcess(argv, 0, "Traceback\n", ""),
            "empty": lambda argv: subprocess.CompletedProcess(argv, 0, "", ""),
            "wrong schema": lambda argv: self._plan_output(argv, candidate, focused, schema="other"),
            "other commit": lambda argv: self._plan_output(argv, "c" * 40, focused),
            "unknown kind": lambda argv: self._plan_output(argv, candidate, {"kind": "full"}),
            "no modules": lambda argv: self._plan_output(argv, candidate, {**focused, "modules": []}),
            "bad module": lambda argv: self._plan_output(argv, candidate, {**focused, "modules": [1]}),
            "scope not a dict": lambda argv: self._plan_output(argv, candidate, "focused"),
        }
        for name, plan in cases.items():
            with self.subTest(name):
                deployer, calls = self._planning_deployer(candidate, plan)
                with mock.patch("agentos.release_checks.candidate_scope",
                                side_effect=AssertionError("driver-side plan must not run")):
                    with self.assertRaisesRegex(DeployError, "required release proof missing") as caught:
                        deployer.gate_candidate(candidate)
                self.assertIn('"candidate_release_plan_unreadable"', str(caught.exception))
                self.assertIn(f'"declarations_commit": "{candidate}"', str(caught.exception))
                self.assertEqual(len(calls), 1, "no gate runs for an unreadable plan")

    def test_impacted_candidate_gate_skips_fly_build_and_records_scope(self):
        candidate = "b" * 40
        scope = {
            "kind": "focused", "reason": "complete_impact_closure",
            "base_commit": "a" * 40,
            "manifest_digest": "sha256:" + "d" * 64,
            "modules": ["test_alpha", "test_structure_ratchet"],
        }
        deployer = Deployer(
            self.config, monotonic=FakeClock().monotonic)
        self._stub_candidate_worktree(deployer, candidate)
        deployer._candidate_gate_scope = mock.Mock(return_value=scope)
        deployer._prepare_fly_gate = mock.Mock(
            side_effect=AssertionError("impacted gate must remain local"))

        def green_gate(argv, **_kwargs):
            self._write_green_gate_verdict(argv)
            return subprocess.CompletedProcess(argv, 0, "green", "")

        deployer._run = mock.Mock(side_effect=green_gate)
        receipt = deployer.gate_candidate(candidate)
        argv = deployer._run.call_args.args[0]
        verdict = (self.state / "verification-evidence" / "deploy"
                   / f"{candidate}.verdict.json")
        self.assertEqual(argv, [
            str(self.python), "-B", *GATE,
            "--gate-module", "test_alpha",
            "--gate-module", "test_structure_ratchet",
            "--verdict-path", str(verdict),
        ])
        self.assertEqual(receipt["binding"]["command"], [
            str(self.python), "-B", *GATE,
            "--gate-module", "test_alpha",
            "--gate-module", "test_structure_ratchet",
        ])
        self.assertEqual(receipt["result"]["gate_scope"], scope)

    def test_wide_focused_scope_prepares_fly_and_forwards_its_options(self):
        deployer = Deployer(self.config)
        self._stub_candidate_worktree(deployer, "b" * 40)
        wide = [f"test_module_{index}" for index in range(FLY_OFFLOAD_MODULES)]
        deployer._candidate_gate_scope = mock.Mock(return_value={
            "kind": "focused", "reason": "fixture", "base_commit": "a" * 40,
            "modules": wide + ["tools/postgres_core_proof.py", "test_x.One.test_a"]})
        deployer._prepare_fly_gate = mock.Mock(return_value=(
            ["--fly-candidate", "b" * 40, "--fly-image", "registry.example/gate@sha256:1",
             "--fly-app", "app", "--fly-region", "lax"], "secret-token"))
        seen = {}
        def green(argv, **kwargs):
            self._write_green_gate_verdict(argv)
            seen["argv"], seen["env"] = list(argv), dict(kwargs["env"])
            return subprocess.CompletedProcess(argv, 0)
        deployer._run = green
        self.assertTrue(deployer.gate_candidate("b" * 40)["result"]["passed"])
        deployer._prepare_fly_gate.assert_called_once()
        self.assertIn("--fly-image", seen["argv"])
        self.assertEqual(seen["env"].get("FLY_API_TOKEN"), "secret-token")
        self.assertNotIn("secret-token", " ".join(seen["argv"]))

    def test_focused_gate_does_not_build_fly_even_when_armed(self):
        deployer = Deployer(self.config)
        self._stub_candidate_worktree(deployer, "b" * 40)
        deployer._prepare_fly_gate = mock.Mock(side_effect=AssertionError("unexpected Fly build"))
        def green(argv, **kwargs):
            self._write_green_gate_verdict(argv)
            self.assertNotIn("FLY_API_TOKEN", kwargs["env"])
            return subprocess.CompletedProcess(argv, 0)
        deployer._run = green
        with mock.patch.dict(os.environ, {FLY_GATE_IMAGE_VAR: "registry.example/gate",
                                        "FLY_API_TOKEN": "must-not-pass"}):
            self.assertTrue(deployer.gate_candidate("b" * 40)["result"]["passed"])
        deployer._prepare_fly_gate.assert_not_called()

    def test_required_fly_gate_offloads_even_a_small_focused_scope(self):
        """The hosted core never runs gate shards itself: AGENTOS_FLY_GATE_REQUIRED=1."""
        from agentos.deploy import FLY_GATE_REQUIRED_VAR
        deployer = Deployer(self.config)
        self._stub_candidate_worktree(deployer, "b" * 40)
        deployer._prepare_fly_gate = mock.Mock(return_value=(["--fly-app", "gate"], "fly-token"))

        def green(argv, **kwargs):
            self._write_green_gate_verdict(argv)
            return subprocess.CompletedProcess(argv, 0)
        deployer._run = green
        with mock.patch.dict(os.environ, {FLY_GATE_IMAGE_VAR: "registry.example/gate",
                                          FLY_GATE_REQUIRED_VAR: "1"}):
            self.assertTrue(deployer.gate_candidate("b" * 40)["result"]["passed"])
        deployer._prepare_fly_gate.assert_called_once()

    def test_diagnostics_preserve_routine_receipts_and_reuse(self):
        candidate = "a" * 40
        mode = "green"

        def run(argv, **kwargs):
            if mode == "exception":
                raise subprocess.TimeoutExpired(argv, 1)
            self._write_green_gate_verdict(argv)
            return subprocess.CompletedProcess(argv, 0 if mode == "green" else 2)

        deployer = Deployer(self.config, run=run)
        self._stub_candidate_worktree(deployer, candidate)
        deployer._prepare_fly_gate = mock.Mock(return_value=([], ""))
        deployer.evaluate_candidate_gate(candidate)
        root = self.state / "verification-evidence" / "deploy"
        original = {path.name: path.read_bytes() for path in root.glob("*.json")}
        self.assertEqual(len(original), 4)
        for mode in ("red", "green", "exception"):
            with self.subTest(mode=mode):
                if mode == "exception":
                    with self.assertRaises(subprocess.TimeoutExpired):
                        deployer.evaluate_candidate_gate(candidate, full_suite=True)
                else:
                    result = deployer.evaluate_candidate_gate(candidate, full_suite=True)
                    self.assertEqual(result["result"]["passed"], mode == "green")
                self.assertEqual(original, {path.name: path.read_bytes() for path in root.glob("*.json")})
                self.assertTrue(deployer._cached_gate_receipt(candidate)["result"]["passed"])
                self.assertTrue((root / "diagnostics" / f"{candidate}.timing.json").exists())
                self.assertFalse((root / "diagnostics" / "tree-tree.json").exists())

    def test_armed_candidate_builds_and_forwards_exact_fly_image(self):
        self.enterContext(mock.patch(
            "agentos.deploy.shutil.which", side_effect=lambda name: f"/usr/bin/{name}"))
        candidate = "1234567890abcdef1234567890abcdef12345678"
        token = "fly-secret-must-not-leak"
        app = "agentos-gate"
        repository = f"registry.fly.io/{app}"
        image = f"{repository}:gate-{candidate[:12]}"
        self.config.fly_api_token_file.write_text(token)
        calls = []
        events = []

        digest = "sha256:" + "ab" * 32

        def run(argv, **kwargs):
            calls.append((argv, kwargs))
            events.append(("run", tuple(argv)))
            if "--metadata-file" in argv:
                metadata = Path(argv[argv.index("--metadata-file") + 1])
                metadata.write_text(
                    json.dumps({"containerimage.digest": digest}),
                    encoding="utf-8")
            if "--verdict-path" in argv:
                self._write_green_gate_verdict(argv)
            return subprocess.CompletedProcess(
                argv, 0, stdout=token, stderr=token)

        deployer = Deployer(
            self.config, run=run,
            monotonic=FakeClock().monotonic,
            registry_http=lambda url, headers: 200)
        self._stub_candidate_worktree(
            deployer, candidate, events=events)
        settings = {
            FLY_GATE_IMAGE_VAR: repository,
            FLY_GATE_APP_VAR: app,
            FLY_GATE_REGION_VAR: "sjc",
        }
        with mock.patch.dict(os.environ, settings):
            receipt = deployer.evaluate_candidate_gate(candidate, full_suite=True)

        sweep = [call for call in calls if self._is_gate_image_sweep(call[0])]
        login, build, gate = [call for call in calls if call not in sweep]
        self.assertEqual([argv[:3] for argv, _ in sweep], [
            ["docker", "image", "ls"], ["docker", "buildx", "prune"]])
        self.assertLess(calls.index(sweep[-1]), calls.index(login))
        self.assertEqual(login[0], [
            "docker", "login", "registry.fly.io", "--username", "x",
            "--password-stdin",
        ])
        self.assertEqual(login[1]["input"], token + "\n")
        self.assertIs(login[1]["capture_output"], True)
        self.assertEqual(build[0], [
            "docker", "buildx", "build",
            "--platform", "linux/amd64",
            "--file", "tools/fly-gate/Dockerfile",
            "--build-arg", f"CANDIDATE_COMMIT={candidate}",
            "--tag", image,
            "--metadata-file",
            str(self.state / f"fly-gate-build-metadata-{candidate}.json"),
            "--push", ".",
        ])
        self.assertEqual(login[1]["cwd"], build[1]["cwd"])
        self.assertIn("diagnostics-candidates", build[1]["cwd"])
        self.assertNotIn("--no-cache", build[0])
        verdict_path = (
            self.state / "verification-evidence" / "deploy" / "diagnostics"
            / f"{candidate}.verdict.json")
        self.assertEqual(gate[0], [
            str(self.python), "-B", "tools/test_gate.py",
            "--verdict-path", str(verdict_path),
            "--fly-candidate", candidate,
            "--fly-image", f"{repository}@{digest}",
            "--fly-app", app,
            "--fly-region", "sjc",
            "--fly-pool-size", "0",
            "--fly-sweep-stale-hours", "24",
            "--fly-hold-path", str(self.state / "fly-gate-reconciliation.json"),
        ])
        self.assertEqual(gate[1]["env"]["FLY_API_TOKEN"], token)
        self.assertFalse(any(token in argument for argv, _kwargs in calls
                             for argument in argv))
        self.assertNotIn(token, json.dumps(receipt))
        first_run = next(index for index, event in enumerate(events)
                         if event[0] == "run")
        self.assertIn(("inspect", "status"), events[:first_run])

    def test_fly_preparation_failure_defers_unless_owner_allows_fallback(self):
        self.enterContext(mock.patch(
            "agentos.deploy.shutil.which", side_effect=lambda name: f"/usr/bin/{name}"))
        candidate = "abcdef1234567890abcdef1234567890abcdef12"
        token = "fly-secret-must-not-leak"
        app = "agentos-gate"
        self.config.fly_api_token_file.write_text(token)
        settings = {
            FLY_GATE_IMAGE_VAR: f"registry.fly.io/{app}",
            FLY_GATE_APP_VAR: app,
            FLY_GATE_REGION_VAR: "sjc",
        }

        reasons = {"authentication": "registry_login_failed",
                   "build": "image_build_failed",
                   "missing-docker": "build_tool_unavailable",
                   "disk-full": "docker_storage_full"}
        for failure, reason in reasons.items():
            with self.subTest(failure=failure):
                calls = []

                def run(argv, **kwargs):
                    if self._is_gate_image_sweep(argv):
                        return subprocess.CompletedProcess(argv, 0, "", "")
                    calls.append((argv, kwargs))
                    if argv[:2] == ["docker", "login"]:
                        if failure == "missing-docker":
                            raise FileNotFoundError("docker")
                        return subprocess.CompletedProcess(
                            argv, 1 if failure == "authentication" else 0,
                            stdout=token, stderr=token)
                    if argv[:3] == ["docker", "buildx", "build"]:
                        return subprocess.CompletedProcess(
                            argv, 1, stdout=token, stderr=token + (
                                " no space left on device" if failure == "disk-full" else ""))
                    self._write_green_gate_verdict(argv)
                    return subprocess.CompletedProcess(argv, 0, "green", "")

                deployer = Deployer(self.config, run=run,
                                    registry_http=lambda url, headers: 200)
                self._stub_candidate_worktree(deployer, candidate)
                stderr = io.StringIO()
                with mock.patch.dict(os.environ, settings), redirect_stderr(stderr):
                    with self.assertRaisesRegex(FlyGateUnavailable, reason):
                        deployer.evaluate_candidate_gate(candidate, full_suite=True)
                self.assertTrue(all(argv[0] == "docker" for argv, _ in calls))
                self.assertFalse(list((self.state / "diagnostics-candidates").iterdir()))
                with mock.patch.dict(os.environ, {**settings, FLY_GATE_FALLBACK_VAR: "1"}), redirect_stderr(stderr):
                    receipt = deployer.evaluate_candidate_gate(candidate, full_suite=True)

                self.assertIn(reason, stderr.getvalue())
                self.assertNotIn(token, stderr.getvalue())

                gate_argv, gate_kwargs = calls[-1]
                self.assertEqual(gate_argv[:3], [
                    str(self.python), "-B", "tools/test_gate.py"])
                self.assertNotIn("--fly-candidate", gate_argv)
                self.assertNotIn("--fly-image", gate_argv)
                self.assertNotIn("FLY_API_TOKEN", gate_kwargs["env"])
                self.assertNotIn(token, json.dumps(receipt))

    def test_gate_build_failure_classifier_uses_fixed_precedence(self):
        built = subprocess.CompletedProcess(
            [], 1, "failed to solve: no space left on device",
            "REMOTE BUILDER UNAVAILABLE: deadline exceeded")
        self.assertEqual(Deployer._classify_fly_gate_build_failure(built),
                         "builder_unavailable")
        for stdout, stderr in ((None, None), ("", ""), ("private diagnostic", None)):
            with self.subTest(stdout=stdout, stderr=stderr):
                self.assertEqual(Deployer._classify_fly_gate_build_failure(
                    subprocess.CompletedProcess([], 1, stdout, stderr)), "unknown")

    def test_failed_gate_builds_retain_only_closed_set_causes(self):
        cases = (
            ("builder_unavailable", "remote builder unavailable"),
            ("build_timeout", "build timed out"),
            ("push_rejected", "push access denied"),
            ("registry_unavailable", "503 service unavailable"),
            ("rate_limited", "429 too many requests"),
            ("authentication_failed", "unauthorized: authentication required"),
            ("disk_full", "no space left on device"),
            ("disk_full", "disk quota exceeded"),
            ("network_error", "connection reset by peer"),
            ("dockerfile_error", "Dockerfile parse error: unknown instruction"),
            ("unknown", "opaque private failure"),
        )
        for tool in ("flyctl", "docker"):
            for cause, message in cases:
                for stream in ("stdout", "stderr"):
                    with self.subTest(tool=tool, cause=cause, message=message, stream=stream):
                        self._assert_failed_gate_build_cause(tool, cause, message, stream)

    def _assert_failed_gate_build_cause(self, tool, cause, message, stream):
        candidate, app, token = "ab" * 20, "agentos-gate", "fo1_secret"
        self.config.fly_api_token_file.write_text(token)
        settings = {FLY_GATE_IMAGE_VAR: f"registry.fly.io/{app}",
                    FLY_GATE_APP_VAR: app, FLY_GATE_REGION_VAR: "sjc",
                    FLY_GATE_FALLBACK_VAR: "0"}
        output = {"stdout": "private-stdout-marker digest: private-build-digest",
                  "stderr": "private-stderr-marker FLY_API_TOKEN=fo1_secret"}
        output[stream] += "\n" + message.upper()
        reason = ("docker_storage_full" if tool == "docker" and
                  "no space left on device" in message else "image_build_failed")

        def run(argv, **kwargs):
            if argv[0] == "flyctl" or argv[:3] == ["docker", "buildx", "build"]:
                return subprocess.CompletedProcess(argv, 1, **output)
            if "--verdict-path" in argv:
                self._write_green_gate_verdict(argv)
            return subprocess.CompletedProcess(argv, 0, "", "")

        deployer = Deployer(self.config, run=run)
        self._stub_candidate_worktree(deployer, candidate)
        which = {"docker": "/bin/docker" if tool == "docker" else None,
                 "flyctl": "/bin/flyctl"}
        stderr, stdout = io.StringIO(), io.StringIO()
        root = self.state / "verification-evidence/deploy/diagnostics"
        timing_path = root / f"{candidate}.timing.json"
        with mock.patch.dict(os.environ, settings), \
                mock.patch("agentos.deploy.shutil.which", side_effect=which.get), \
                mock.patch.object(deployer, "_sweep_fly_gate_images"), \
                mock.patch.object(deployer, "_digest_lines") as digest_lines, \
                redirect_stderr(stderr), redirect_stdout(stdout):
            with self.assertRaises(FlyGateUnavailable) as raised:
                deployer.evaluate_candidate_gate(candidate, full_suite=True)
            self.assertEqual(str(raised.exception), "fly_gate_unavailable: " + reason)
            failed_timing = json.loads(timing_path.read_text())
            self.assertEqual(failed_timing["preparation_detail"], {"cause": cause})
            self.assertEqual(failed_timing["preparation_outcome"], reason)
            self.assertEqual(stderr.getvalue(), "")
            with mock.patch.dict(os.environ, {FLY_GATE_FALLBACK_VAR: "1"}):
                receipt = deployer.evaluate_candidate_gate(candidate, full_suite=True)
            digest_lines.assert_not_called()
        self.assertEqual(deployer._fly_gate_digest_lines, [])
        self.assertTrue(receipt["result"]["passed"])
        self.assertEqual(receipt["deployment_timing"]["preparation_detail"], {"cause": cause})
        self.assertEqual(receipt["deployment_timing"]["preparation_outcome"], reason)
        self.assertEqual(json.loads(timing_path.read_text()), receipt["deployment_timing"])
        self.assertEqual(stderr.getvalue(),
                         f"deploy: Fly offload unavailable ({reason}); running complete local gate\n")
        self.assertEqual(stdout.getvalue(), "")
        recorded = json.dumps([failed_timing, receipt, str(raised.exception), stderr.getvalue()])
        recorded += "".join(path.read_text() for path in root.glob("*.json"))
        for private in (token, "FLY_API_TOKEN=", "private-stdout-marker",
                        "private-stderr-marker", "private-build-digest", message.upper()):
            self.assertNotIn(private, recorded)

    def test_fly_image_repository_must_match_configured_app(self):
        candidate = "abcdef1234567890abcdef1234567890abcdef12"
        self.config.fly_api_token_file.write_text("fly-secret")
        deployer = Deployer(self.config)
        deployer._run = mock.Mock()
        settings = {
            FLY_GATE_IMAGE_VAR: "registry.fly.io/a-different-app",
            FLY_GATE_APP_VAR: "agentos-gate",
            FLY_GATE_REGION_VAR: "sjc",
        }

        with mock.patch.dict(os.environ, settings):
            with self.assertRaisesRegex(FlyGateUnavailable, "configuration_incomplete_or_mismatched"):
                deployer._prepare_fly_gate(candidate, self.repo)
        deployer._run.assert_not_called()

    @staticmethod
    def _is_gate_image_sweep(argv):
        return argv[:2] == ["docker", "image"] or argv[:3] == ["docker", "buildx", "prune"]

    def _gate_image_listing(self, repository, candidate):
        """Rows as `docker image ls` prints them, deliberately unsorted and
        including other repositories the reference filter would not hide
        from a misbehaving daemon."""
        def row(repo, tag, day):
            return f"{repo}\t{tag}\t2026-10-{day:02d} 11:17:34 -0700 PDT"
        gate = [row(repository, f"gate-{index:012x}", 10 + index) for index in range(1, 9)]
        return "\n".join([
            gate[3], gate[7], gate[0],
            row(repository, f"gate-{candidate[:12]}", 1),     # oldest: candidate
            row(repository, "gate-" + "a" * 12, 2),           # deployed commit
            row(repository, "gate-poc-amd64", 3),             # not a candidate tag
            row(repository, "cell-sweb-123", 3),              # other tag family
            row("registry.fly.io/agentos-exec-claude", "gate-" + "b" * 12, 4),
            row("starryzhang/sweb.eval.x86_64.honojs_1776_hono-4329", "latest", 5),
            row("agentos-study-sveltejs-svelte-16509", "20260917", 5),
            f"{repository}\tgate-{'c' * 12}\tnot a date",
            gate[1], gate[6], gate[2], gate[5], gate[4],
        ])

    def test_gate_image_sweep_keeps_newest_and_protected_images_of_gate_repository_only(self):
        candidate = "abcdef1234567890abcdef1234567890abcdef12"
        repository = "registry.fly.io/agentos-gate"
        calls = []

        def run(argv, **kwargs):
            calls.append(argv)
            if argv[:3] == ["docker", "image", "ls"]:
                return subprocess.CompletedProcess(
                    argv, 0, self._gate_image_listing(repository, candidate), "")
            return subprocess.CompletedProcess(argv, 0, "", "")

        deployer = Deployer(self.config, run=run)
        with redirect_stderr(io.StringIO()):
            removed = deployer._sweep_fly_gate_images(repository, candidate, {"PATH": "/bin"})

        expected = [f"{repository}:gate-{index:012x}" for index in (3, 2, 1)]
        self.assertEqual(removed, expected)
        self.assertEqual(
            [argv for argv in calls if argv[:3] == ["docker", "image", "rm"]],
            [["docker", "image", "rm", reference] for reference in expected])
        self.assertEqual(calls[0], [
            "docker", "image", "ls", "--format",
            "{{.Repository}}\t{{.Tag}}\t{{.CreatedAt}}", repository])
        self.assertEqual(calls[-1], [
            "docker", "buildx", "prune", "--force", "--filter", "until=24h"])
        self.assertFalse(any("--force" in argv or "-f" in argv
                             for argv in calls if argv[:3] == ["docker", "image", "rm"]))

    def test_gate_image_sweep_without_deployed_commit_removes_no_image(self):
        self.config.deployment_file.unlink()
        calls = []

        def run(argv, **kwargs):
            calls.append(argv)
            if argv[:3] == ["docker", "image", "ls"]:
                return subprocess.CompletedProcess(
                    argv, 0, self._gate_image_listing("registry.fly.io/agentos-gate", "f" * 40), "")
            return subprocess.CompletedProcess(argv, 0, "", "")

        stderr = io.StringIO()
        with redirect_stderr(stderr):
            removed = Deployer(self.config, run=run)._sweep_fly_gate_images(
                "registry.fly.io/agentos-gate", "f" * 40, {})
        self.assertEqual(removed, [])
        self.assertFalse(any(argv[:3] == ["docker", "image", "rm"] for argv in calls))
        self.assertIn(["docker", "buildx", "prune", "--force", "--filter", "until=24h"], calls)
        self.assertIn("deployed commit unknown", stderr.getvalue())

    def test_gate_image_sweep_failure_never_fails_the_gate(self):
        self.enterContext(mock.patch(
            "agentos.deploy.shutil.which", side_effect=lambda name: f"/usr/bin/{name}"))
        candidate = "1234567890abcdef1234567890abcdef12345678"
        app = "agentos-gate"
        repository = f"registry.fly.io/{app}"
        digest = "sha256:" + "cd" * 32
        self.config.fly_api_token_file.write_text("fly-secret")
        settings = {FLY_GATE_IMAGE_VAR: repository, FLY_GATE_APP_VAR: app,
                    FLY_GATE_REGION_VAR: "sjc"}
        failures = ("list-raises", "list-fails", "remove-fails", "prune-raises")
        for failure in failures:
            with self.subTest(failure=failure):
                calls = []

                def run(argv, **kwargs):
                    calls.append(argv)
                    if argv[:3] == ["docker", "image", "ls"]:
                        if failure == "list-raises":
                            raise FileNotFoundError("docker")
                        return subprocess.CompletedProcess(
                            argv, 1 if failure == "list-fails" else 0,
                            self._gate_image_listing(repository, candidate), "")
                    if argv[:3] == ["docker", "image", "rm"] and failure == "remove-fails":
                        return subprocess.CompletedProcess(argv, 1, "", "conflict")
                    if argv[:3] == ["docker", "buildx", "prune"] and failure == "prune-raises":
                        raise subprocess.SubprocessError("prune")
                    if "--metadata-file" in argv:
                        Path(argv[argv.index("--metadata-file") + 1]).write_text(
                            json.dumps({"containerimage.digest": digest}), encoding="utf-8")
                    if "--verdict-path" in argv:
                        self._write_green_gate_verdict(argv)
                    return subprocess.CompletedProcess(argv, 0, "", "")

                deployer = Deployer(self.config, run=run, monotonic=FakeClock().monotonic,
                                    registry_http=lambda url, headers: 200)
                self._stub_candidate_worktree(deployer, candidate)
                stderr = io.StringIO()
                with mock.patch.dict(os.environ, settings), redirect_stderr(stderr):
                    receipt = deployer.evaluate_candidate_gate(candidate, full_suite=True)
                self.assertTrue(receipt["result"]["passed"])
                gate_argv = calls[-1]
                self.assertIn(f"{repository}@{digest}", gate_argv)
                self.assertIn("deploy: gate image", stderr.getvalue())
                if failure == "remove-fails":
                    self.assertEqual(
                        sum(argv[:3] == ["docker", "image", "rm"] for argv in calls), 3)

    def test_fly_infrastructure_retries_without_parking_candidate(self):
        deployer = Deployer(self.config)
        with mock.patch.object(deployer, 'validate_checkout', return_value='old'), \
                mock.patch.object(deployer, 'fetch_candidate', return_value='new'), \
                mock.patch.object(deployer, 'active_planning_jobs', return_value=0), \
                mock.patch.object(deployer, '_cached_gate_receipt', return_value=None), \
                mock.patch.object(deployer, 'gate_candidate', side_effect=FlyGateUnavailable('docker_storage_full')) as gate:
            for _ in range(2):
                self.assertEqual(deployer.observe()['reason'], 'fly_gate_unavailable')
            self.assertEqual(gate.call_count, 2)
        self.assertIsNone(deployer._candidate_failure('new'))

    def test_unsettled_fly_resources_block_even_a_new_candidate(self):
        deployer = Deployer(self.config)
        deployer._write_fly_gate_hold({'commit': 'old-candidate', 'infrastructure_blockers': [
            {'reason': 'fly_cleanup_unavailable', 'machine_id': 'm1', 'retryable': False}]})
        with mock.patch.object(deployer, 'validate_checkout', return_value='old'), \
                mock.patch.object(deployer, 'fetch_candidate', return_value='new'), \
                mock.patch.object(deployer, 'gate_candidate') as gate:
            result = deployer.observe()
        self.assertEqual(result['reason'], 'fly_reconciliation_required')
        gate.assert_not_called()

    def test_fly_hold_reconciles_only_confirmed_cleanup_and_preserves_test_red(self):
        self.config.fly_api_token_file.write_text('private-token')
        deployer = Deployer(self.config)
        for observed, failed, machine_id in [(False, [], 'm1'), (True, [], None), (True, [], 'm1'), (True, ['test_red'], 'm1')]:
            data = deployer._attestation()
            if failed:
                data['failed_candidate'] = {'commit': 'candidate', 'failed_modules': failed}
            else:
                data.pop('failed_candidate', None)
            deployer._write_attestation(data)
            deployer._write_fly_gate_hold({'commit': 'candidate', 'infrastructure_blockers': [
                {'app': 'app', 'machine_id': machine_id, 'retryable': False}]})
            with mock.patch('agentos.runner.fly_gate.FlyCliTransport.cleanup_observed', return_value=observed) as read, \
                    mock.patch('agentos.runner.fly_gate.FlyCliTransport.destroy_recorded',
                               return_value={'destroyed': False, 'error': 'Machines API 500'}), \
                    mock.patch('agentos.runner.fly_gate.FlyCliTransport.census_since', return_value=None):
                _, remaining = deployer._reconcile_fly_blockers()
            settled = observed and bool(machine_id)
            self.assertEqual(bool(remaining), not settled)
            self.assertEqual(read.call_count, int(bool(machine_id)))
            self.assertEqual('failed_candidate' in deployer._attestation(), bool(failed))
            self.assertNotIn('private-token', json.dumps(deployer._fly_gate_hold()))

    def _unobserved_hold(self, deployer, commit='candidate', **extra):
        deployer._write_fly_gate_hold({'commit': commit, 'infrastructure_blockers': [
            {'app': 'app', 'reason': 'fly_gate_outcome_unobserved', 'retryable': False}], **extra})
        return deployer._fly_gate_hold()['pending']

    def _unchanged_hold_cycle(self, deployer, *, fly_core):
        released = {'deployed_commit': 'current', 'image_digest': 'sha256:image', 'machine_id': 'core'}
        with mock.patch.object(deployer, 'validate_checkout', return_value='current'), \
                mock.patch.object(deployer, 'fetch_candidate', return_value='current'), \
                mock.patch.object(deployer, 'discard_candidate_stage'), \
                mock.patch.object(deployer, '_deploy_target', return_value='fly-core' if fly_core else 'local'), \
                mock.patch.object(deployer, '_fly_core_release', return_value=released):
            return deployer.observe()

    def test_unchanged_cycle_clears_idless_hold_and_records_its_census(self):
        self.config.fly_api_token_file.write_text('private-token')
        deployer = Deployer(self.config)
        census = {'created_after_hold': [], 'running': [], 'names': [], 'gate_machines': 0}
        for fly_core in (False, True):
            with self.subTest(fly_core=fly_core):
                pending = self._unobserved_hold(deployer)
                with mock.patch('agentos.runner.fly_gate.FlyCliTransport.census_since', return_value=census) as read, \
                        mock.patch('agentos.deploy.deployment_transaction', wraps=deployment_transaction) as lock:
                    result = self._unchanged_hold_cycle(deployer, fly_core=fly_core)
                self.assertEqual(result['status'], 'unchanged')
                self.assertEqual(result['fly_reconciliation'], {'status': 'cleared',
                    'blocked_candidate': 'candidate', 'infrastructure_blockers': []})
                lock.assert_called_once_with(self.config, gate=True)
                read.assert_called_once_with(pending['written_at'], candidate='candidate', names=[])
                hold = deployer._fly_gate_hold()
                self.assertIsNone(hold['pending'])
                self.assertEqual(hold['history'][-1]['terminal_cleanup_observed'], [
                    {'app': 'app', 'reason': 'fly_gate_outcome_unobserved', 'census': census}])

    def test_unchanged_cycle_retains_hold_when_census_finds_a_running_gate_machine(self):
        self.config.fly_api_token_file.write_text('private-token')
        deployer = Deployer(self.config)
        census = {'created_after_hold': [], 'running': [{'id': 'running', 'state': 'started'}],
                  'names': ['agentos-gate-running']}
        for fly_core in (False, True):
            with self.subTest(fly_core=fly_core):
                pending = self._unobserved_hold(deployer)
                history = deployer._fly_gate_hold()['history']
                with mock.patch('agentos.runner.fly_gate.FlyCliTransport.census_since', return_value=census):
                    result = self._unchanged_hold_cycle(deployer, fly_core=fly_core)
                self.assertEqual(result['status'], 'unchanged')
                self.assertEqual(result['fly_reconciliation'], {'status': 'pending',
                    'blocked_candidate': 'candidate', 'infrastructure_blockers': pending['infrastructure_blockers']})
                self.assertEqual(deployer._fly_gate_hold()['pending'], pending)
                self.assertEqual(deployer._fly_gate_hold()['history'], history)

    def test_unchanged_cycle_without_hold_never_takes_gate_lock_or_calls_fly(self):
        deployer = Deployer(self.config)
        with mock.patch('agentos.deploy.deployment_transaction') as lock, \
                mock.patch('agentos.runner.fly_gate.FlyCliTransport') as transport:
            for fly_core in (False, True):
                result = self._unchanged_hold_cycle(deployer, fly_core=fly_core)
                self.assertEqual(result['status'], 'unchanged')
                self.assertNotIn('fly_reconciliation', result)
        lock.assert_not_called()
        transport.assert_not_called()

    def test_unchanged_cycle_reports_busy_gate_lock_without_failing(self):
        deployer = Deployer(self.config)
        pending = self._unobserved_hold(deployer)
        with deployment_transaction(self.config, gate=True), \
                mock.patch('agentos.runner.fly_gate.FlyCliTransport') as transport:
            for fly_core in (False, True):
                result = self._unchanged_hold_cycle(deployer, fly_core=fly_core)
                self.assertEqual(result['status'], 'unchanged')
                self.assertEqual(result['fly_reconciliation']['status'], 'busy')
        transport.assert_not_called()
        self.assertEqual(deployer._fly_gate_hold()['pending'], pending)

    def test_hold_records_dispatch_time_and_keeps_gate_recorded_ids_for_the_same_candidate(self):
        from agentos.runner.fly_gate import record_machine_in_hold
        deployer = Deployer(self.config)
        pending = self._unobserved_hold(deployer)
        self.assertIsInstance(pending['written_at'], float)
        self.assertEqual(pending['machine_ids'], [])
        hold_path = self.state / 'fly-gate-reconciliation.json'
        self.assertTrue(record_machine_in_hold(hold_path, 'm1'))
        self.assertTrue(record_machine_in_hold(hold_path, 'm2'))
        # The post-gate rewrite for the same candidate keeps the dispatch time and ids.
        deployer._write_fly_gate_hold({'commit': 'candidate', 'infrastructure_blockers': [
            {'app': 'app', 'reason': 'fly_cleanup_unavailable', 'machine_id': 'm2', 'retryable': False}]})
        rewritten = deployer._fly_gate_hold()['pending']
        self.assertEqual((rewritten['written_at'], rewritten['machine_ids']), (pending['written_at'], ['m1', 'm2']))
        later = self._unobserved_hold(deployer, commit='other')
        self.assertEqual(later['machine_ids'], [])
        self.assertGreaterEqual(later['written_at'], pending['written_at'])

    def test_idless_hold_clears_only_on_an_empty_census_recorded_as_evidence(self):
        self.config.fly_api_token_file.write_text('private-token')
        deployer = Deployer(self.config)
        empty = {'schema': 'agentos.fly-gate-census.v1', 'created_after_hold': [], 'running': [],
                 'names': ['agentos-gate-1-old'], 'gate_machines': 1}
        newer = {**empty, 'created_after_hold': [{'id': 'n1', 'state': 'stopped'}]}
        running = {**empty, 'running': [{'id': 'r1', 'state': 'started'}]}
        for census, cleared in ((None, False), (newer, False), (running, False), (empty, True)):
            with self.subTest(census=census):
                self._unobserved_hold(deployer)
                with mock.patch('agentos.runner.fly_gate.FlyCliTransport.census_since', return_value=census) as read:
                    _, remaining = deployer._reconcile_fly_blockers()
                self.assertEqual(read.call_count, 1)
                self.assertEqual(remaining == [], cleared)
                hold = deployer._fly_gate_hold()
                self.assertEqual(hold['pending'] is None, cleared)
                if cleared:
                    evidence = hold['history'][-1]['terminal_cleanup_observed']
                    self.assertEqual(evidence[0]['census'], empty)
                    self.assertEqual(evidence[0]['reason'], 'fly_gate_outcome_unobserved')
                deployer._write_fly_gate_hold(None)

    def test_legacy_hold_without_dispatch_time_or_with_the_named_machine_stays(self):
        self.config.fly_api_token_file.write_text('private-token')
        deployer = Deployer(self.config)
        empty = {'created_after_hold': [], 'running': [], 'names': ['agentos-gate-2-named']}
        with mock.patch('agentos.runner.fly_gate.FlyCliTransport.census_since', return_value=empty) as read:
            self._unobserved_hold(deployer)
            path = self.state / 'fly-gate-reconciliation.json'
            data = json.loads(path.read_text())
            del data['pending']['written_at']
            path.write_text(json.dumps(data))
            self.assertTrue(deployer._reconcile_fly_blockers()[1])
            self.assertEqual(read.call_count, 0)
            deployer._write_fly_gate_hold({'commit': 'c', 'infrastructure_blockers': [
                {'app': 'app', 'reason': 'fly_shard_unavailable', 'machine_name': 'agentos-gate-2-named',
                 'machine_id': None, 'retryable': False}]})
            self.assertTrue(deployer._reconcile_fly_blockers()[1])
            self.assertEqual(read.call_count, 1)

    def test_every_recorded_machine_id_must_settle_before_the_hold_clears(self):
        self.config.fly_api_token_file.write_text('private-token')
        deployer = Deployer(self.config)
        settled = {'m1': True, 'm2': False}
        empty = {'created_after_hold': [], 'running': [], 'names': []}
        self._unobserved_hold(deployer, machine_ids=['m1', 'm2'])
        with mock.patch('agentos.runner.fly_gate.FlyCliTransport.cleanup_observed',
                        side_effect=lambda machine_id: settled[machine_id]), \
                mock.patch('agentos.runner.fly_gate.FlyCliTransport.destroy_recorded',
                           return_value={'destroyed': False, 'error': 'Machine is started, not at rest'}), \
                mock.patch('agentos.runner.fly_gate.FlyCliTransport.census_since', return_value=empty):
            _, remaining = deployer._reconcile_fly_blockers()
            self.assertEqual([item['machine_id'] for item in remaining], ['m2'])
            self.assertIsNotNone(deployer._fly_gate_hold()['pending'])
            settled['m2'] = True
            _, remaining = deployer._reconcile_fly_blockers()
        self.assertEqual(remaining, [])
        history = deployer._fly_gate_hold()['history'][-1]['terminal_cleanup_observed']
        self.assertEqual(sorted(item.get('machine_id') for item in history if 'machine_id' in item), ['m2'])

    def _machines_api_fake(self, machines, *, delete_status=200):
        """In-memory Machines API: GET one Machine, DELETE one Machine; records every call."""
        calls = []

        def http(method, url, body, headers):
            self.assertEqual(headers.get('Authorization'), 'Bearer private-token')
            machine_id = url.split('/machines/', 1)[1].split('?')[0]
            calls.append((method, machine_id))
            row = machines.get(machine_id)
            if row is None or row['state'] == 'destroyed':
                return 404, '{"error":"not found"}'
            if method == 'DELETE':
                if delete_status != 200:
                    return delete_status, '{"error":"refused"}'
                row['state'] = 'destroyed'
            return 200, json.dumps({'id': machine_id, **row})
        return http, calls

    def test_driver_sweeps_its_own_recorded_resting_gate_machines_and_keeps_running_ones(self):
        # The hosted core restarted mid-gate three times on 2026-10-12 and
        # left its recorded shards stopped but never destroyed; every later
        # tick deferred until an operator destroyed them by hand.
        self.config.fly_api_token_file.write_text('private-token')
        deployer = Deployer(self.config)
        machines = {
            'rest': {'name': 'agentos-gate-1-aaaa', 'state': 'stopped'},
            'never': {'name': 'agentos-gate-2-bbbb', 'state': 'created'},
            'run': {'name': 'agentos-gate-3-cccc', 'state': 'started'},
            'stray': {'name': 'agentos-gate-4-dddd', 'state': 'stopped'},  # not recorded by the hold
            'other': {'name': 'agentos-exec-worker', 'state': 'stopped'},
        }
        http, calls = self._machines_api_fake(machines)
        empty = {'created_after_hold': [], 'running': [], 'names': []}
        self._unobserved_hold(deployer, machine_ids=['rest', 'never', 'run', 'other'])
        with mock.patch('agentos.runner.fly_gate.machines_http', http), \
                mock.patch('agentos.runner.fly_gate.FlyCliTransport.census_since', return_value=empty):
            _, remaining = deployer._reconcile_fly_blockers()
            self.assertEqual(sorted(item['machine_id'] for item in remaining), ['other', 'run'])
            by_id = {item['machine_id']: item['sweep'] for item in remaining}
            self.assertIn('started', by_id['run']['error'])
            self.assertIn('not a gate Machine', by_id['other']['error'])
            self.assertEqual(machines['run']['state'], 'started')
            self.assertEqual(machines['other']['state'], 'stopped')
            self.assertIsNotNone(deployer._fly_gate_hold()['pending'])
            machines['run']['state'] = 'stopped'
            machines['other']['state'] = 'destroyed'
            _, remaining = deployer._reconcile_fly_blockers()
        self.assertEqual(remaining, [])
        self.assertIsNone(deployer._fly_gate_hold()['pending'])
        self.assertEqual(machines['stray']['state'], 'stopped')
        self.assertNotIn(('DELETE', 'stray'), calls)
        self.assertEqual(sorted(machine_id for method, machine_id in calls if method == 'DELETE'),
                         ['never', 'rest', 'run'])
        history = deployer._fly_gate_hold()['history']
        destroyed = {item['machine_id']: item for entry in history
                     for item in entry['terminal_cleanup_observed'] if item.get('destroyed')}
        self.assertEqual(sorted(destroyed), ['never', 'rest', 'run'])
        self.assertEqual((destroyed['rest']['state'], destroyed['rest']['name']), ('stopped', 'agentos-gate-1-aaaa'))
        self.assertNotIn('private-token', json.dumps(deployer._fly_gate_hold()))

    def test_idless_shard_hold_sweeps_its_resting_named_machine_and_ignores_other_gate_runs(self):
        # 2026-11-16: a hold naming agentos-gate-10-483a44073e9c with no id
        # deferred the release 19:37Z-21:24Z. Its own shard stayed stopped
        # and operator landings kept creating gate Machines on the same app.
        self.config.fly_api_token_file.write_text('private-token')
        deployer = Deployer(self.config)
        name = 'agentos-gate-10-483a44073e9c'
        deployer._write_fly_gate_hold({'commit': 'candidate', 'infrastructure_blockers': [
            {'app': 'app', 'reason': 'fly_shard_unavailable', 'machine_name': name,
             'machine_id': None, 'retryable': False}]})
        after = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(time.time() + 60))

        def machine(machine_name, state, candidate):
            return {'name': machine_name, 'state': state, 'created_at': after,
                    'config': {'metadata': {'candidate': candidate, 'gate_shard': '1'}}}
        machines = {
            'shard': machine(name, 'started', 'candidate'),
            'landing': machine('agentos-gate-3-ffff', 'started', 'operator-composed'),
            'landed': machine('agentos-gate-4-eeee', 'stopped', 'operator-composed'),
        }
        state = {'list_status': 500}
        calls = []

        def http(method, url, body, headers):
            path = url.split('/apps/app', 1)[1]
            calls.append((method, path))
            if path == '/machines':
                rows = [{'id': key, **row} for key, row in machines.items() if row['state'] != 'destroyed']
                return state['list_status'], json.dumps(rows)
            machine_id = path.split('/machines/', 1)[1].split('?')[0]
            row = machines.get(machine_id)
            if row is None or row['state'] == 'destroyed':
                return 404, '{"error":"not found"}'
            if method == 'DELETE':
                row['state'] = 'destroyed'
            return 200, json.dumps({'id': machine_id, **row})
        with mock.patch('agentos.runner.fly_gate.machines_http', http):
            for list_status, shard_state in ((500, 'started'), (200, 'started'), (200, 'stopped')):
                with self.subTest(list_status=list_status, shard_state=shard_state):
                    state['list_status'] = list_status
                    machines['shard']['state'] = shard_state
                    _, remaining = deployer._reconcile_fly_blockers()
                    if shard_state == 'started':
                        # An unreadable census, or the named shard still running, keeps the hold.
                        self.assertEqual(len(remaining), 1)
                        self.assertIsNotNone(deployer._fly_gate_hold()['pending'])
                        self.assertNotIn('DELETE', [method for method, _ in calls])
        self.assertEqual(remaining, [])
        self.assertIsNone(deployer._fly_gate_hold()['pending'])
        self.assertEqual([path for method, path in calls if method == 'DELETE'], ['/machines/shard?force=true'])
        self.assertEqual((machines['landing']['state'], machines['landed']['state']), ('started', 'stopped'))
        [destroyed, cleared] = deployer._fly_gate_hold()['history'][-1]['terminal_cleanup_observed']
        self.assertEqual((destroyed['machine_id'], destroyed['name'], destroyed['state'], destroyed['destroyed']),
                         ('shard', name, 'stopped', True))
        self.assertEqual(sorted(row['id'] for row in cleared['census']['foreign']), ['landed', 'landing'])
        self.assertEqual(cleared['census']['running'], [])
        self.assertNotIn('private-token', json.dumps(deployer._fly_gate_hold()))

    def test_recorded_machine_destroy_failure_keeps_the_hold_with_the_error_in_evidence(self):
        self.config.fly_api_token_file.write_text('private-token')
        deployer = Deployer(self.config)
        machines = {'rest': {'name': 'agentos-gate-1-aaaa', 'state': 'stopped'}}
        http, calls = self._machines_api_fake(machines, delete_status=500)
        self._unobserved_hold(deployer, machine_ids=['rest'])
        with mock.patch('agentos.runner.fly_gate.machines_http', http), \
                mock.patch('agentos.runner.fly_gate.time.sleep'), \
                mock.patch('agentos.runner.fly_gate.FlyCliTransport.census_since', return_value=None):
            with mock.patch.object(deployer, 'validate_checkout', return_value='old'), \
                    mock.patch.object(deployer, 'fetch_candidate', return_value='new'), \
                    mock.patch.object(deployer, 'gate_candidate') as gate:
                result = deployer.observe()
        gate.assert_not_called()
        self.assertEqual(result['reason'], 'fly_reconciliation_required')
        [blocker] = [item for item in result['infrastructure_blockers'] if item.get('machine_id') == 'rest']
        self.assertEqual(blocker['sweep']['destroyed'], False)
        self.assertIn('Machines API 500', blocker['sweep']['error'])
        self.assertEqual(machines['rest']['state'], 'stopped')
        self.assertEqual(deployer._fly_gate_hold()['history'], [])
        self.assertIsNotNone(deployer._fly_gate_hold()['pending'])

    def test_operator_sweep_uses_the_configured_app_and_private_token(self):
        deployer = Deployer(self.config)
        with mock.patch.dict(os.environ, {FLY_GATE_APP_VAR: ''}):
            with self.assertRaisesRegex(DeployError, 'not configured'):
                deployer.sweep_fly_machines()
        with mock.patch.dict(os.environ, {FLY_GATE_APP_VAR: 'app', FLY_GATE_REGION_VAR: 'lax'}):
            with self.assertRaisesRegex(DeployError, 'unreadable'):
                deployer.sweep_fly_machines()
            self.config.fly_api_token_file.write_text('private-token')
            census = {'running': [], 'swept': [{'id': 'old'}]}
            with mock.patch('agentos.runner.fly_gate.FlyCliTransport.census_after_run', return_value=census):
                self.assertEqual(deployer.sweep_fly_machines(), census)

    def test_direct_gate_retains_unobserved_fly_hold_across_candidates(self):
        candidate = 'a' * 40
        self.config.deployment_file.unlink()  # managed-clone gate needs no deploy attestation
        deployer = Deployer(self.config, run=mock.Mock(return_value=subprocess.CompletedProcess([], 1)))
        self._stub_candidate_worktree(deployer, candidate)
        deployer._prepare_fly_gate = mock.Mock(return_value=(['--fly-app', 'app'], 'secret'))
        receipt = deployer.evaluate_candidate_gate(candidate, full_suite=True)
        self.assertFalse(receipt['result']['passed'])
        self.assertEqual(deployer._fly_gate_hold()['pending']['commit'], candidate)
        for next_candidate in (candidate, 'b' * 40):
            other = Deployer(self.config, run=mock.Mock())
            with self.assertRaises(FlyGateReconciliationRequired):
                other.evaluate_candidate_gate(next_candidate, full_suite=True)
            other._run.assert_not_called()

    def test_release_tick_discard_spares_a_running_diagnostics_stage(self):
        # 2026-10-13/14: the nightly gate ran on main == the served commit, and
        # the release tick's unchanged-cycle discard removed its worktree mid-run.
        candidate = 'a' * 40
        self.config.deployment_file.unlink()
        deployer = Deployer(self.config)
        self._stub_candidate_worktree(deployer, candidate)
        deployer._prepare_fly_gate = mock.Mock(return_value=([], ''))
        leftover = self.state / 'diagnostics-candidates' / 'old-stage'
        leftover.mkdir(parents=True)
        tick = Deployer(self.config)
        tick.git = mock.Mock(return_value=subprocess.CompletedProcess([], 0, '', ''))
        staged = []
        def run(argv, **kwargs):
            staged.append(Path(kwargs['cwd']))
            tick.discard_candidate_stage(candidate)
            tick.sweep_stale_candidates()
            self.assertTrue(Path(kwargs['cwd']).is_dir(), 'the release tick removed the running stage')
            self._write_green_gate_verdict(argv)
            return subprocess.CompletedProcess(argv, 0)
        deployer._run = run
        receipt = deployer.evaluate_candidate_gate(candidate, full_suite=True)
        self.assertTrue(receipt['result']['passed'])
        self.assertEqual(staged[0].parent, self.state / 'diagnostics-candidates')
        self.assertFalse(leftover.exists(), 'a stage left by an interrupted run is reclaimed')
        self.assertEqual(list((self.state / 'diagnostics-candidates').iterdir()), [])

    def test_public_gate_serializes_before_any_candidate_work(self):
        deployer = Deployer(self.config, run=mock.Mock())
        with deployment_transaction(self.config, gate=True), self.assertRaises(FlyGateUnavailable):
            deployer.evaluate_candidate_gate('a' * 40)
        deployer._run.assert_not_called()

    def test_gate_lock_wait_enters_once_the_holder_releases_within_budget(self):
        import fcntl
        from agentos import deploy as deploy_mod
        holder = os.open(self.state / 'candidate-gate.lock', os.O_CREAT | os.O_RDWR, 0o600)
        self.addCleanup(os.close, holder)
        fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
        polls = []

        def release(seconds):
            polls.append(seconds)
            fcntl.flock(holder, fcntl.LOCK_UN)
        with mock.patch.object(deploy_mod.time, 'sleep', release):
            with deployment_transaction(self.config, gate=True, wait_seconds=30.0):
                entered = True
        self.assertTrue(entered)
        self.assertEqual(polls, [deploy_mod.GATE_LOCK_POLL_SECONDS])

    def test_gate_lock_wait_refuses_when_the_budget_runs_out(self):
        from agentos import deploy as deploy_mod
        clock = iter([0.0, 0.0, 1.0, 2.0, 3.0, 4.0])
        with deployment_transaction(self.config, gate=True), \
                mock.patch.object(deploy_mod.time, 'monotonic', lambda: next(clock)), \
                mock.patch.object(deploy_mod.time, 'sleep', lambda seconds: None), \
                self.assertRaisesRegex(FlyGateUnavailable, 'owns the deploy lock'):
            with deployment_transaction(self.config, gate=True, wait_seconds=2.5):
                self.fail('the lock was never released')

    def test_driver_reports_waiting_for_and_acquiring_the_gate_lock(self):
        import fcntl
        from agentos import deploy as deploy_mod
        holder = os.open(self.state / 'candidate-gate.lock', os.O_CREAT | os.O_RDWR, 0o600)
        self.addCleanup(os.close, holder)
        fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
        stdout = io.StringIO()

        def release(seconds):
            self.assertEqual(stdout.getvalue().splitlines(),
                             ['deploy: waiting for the candidate-gate lock (up to 900 s)'])
            fcntl.flock(holder, fcntl.LOCK_UN)
        with deployment_transaction(self.config), redirect_stdout(stdout), \
                mock.patch.object(deploy_mod.time, 'sleep', release):
            with deployment_transaction(self.config, gate=True, wait_seconds=900.0):
                pass
        lines = stdout.getvalue().splitlines()
        self.assertEqual(len(lines), 2)
        self.assertEqual(lines[0], 'deploy: waiting for the candidate-gate lock (up to 900 s)')
        self.assertRegex(lines[1], r'^deploy: acquired the candidate-gate lock after \d+ s$')

    def test_driver_reports_no_acquisition_when_the_gate_lock_is_refused(self):
        stdout = io.StringIO()
        with deployment_transaction(self.config, gate=True), deployment_transaction(self.config), \
                redirect_stdout(stdout), self.assertRaises(FlyGateUnavailable):
            with deployment_transaction(self.config, gate=True):
                self.fail('the lock is held')
        self.assertEqual(stdout.getvalue().splitlines(),
                         ['deploy: waiting for the candidate-gate lock (up to 0 s)'])

    def test_gate_lock_outside_the_driver_prints_nothing(self):
        stdout = io.StringIO()
        with redirect_stdout(stdout), deployment_transaction(self.config, gate=True):
            pass
        self.assertEqual(stdout.getvalue(), '')

    def test_merge_gate_polls_until_the_holder_releases(self):
        import fcntl
        from agentos import deploy as deploy_mod
        self.assertGreaterEqual(deploy_mod.MERGE_GATE_LOCK_WAIT_SECONDS, 2700)
        self.assertEqual(deploy_mod.GATE_LOCK_POLL_SECONDS, 1.0)
        deployer = Deployer(self.config, run=mock.Mock())
        holder = os.open(self.state / 'candidate-gate.lock', os.O_CREAT | os.O_RDWR, 0o600)
        self.addCleanup(os.close, holder)
        fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
        polls = []
        clock = iter([0.0, 300.0, 540.0, 600.0])

        def release_after_polling(seconds):
            gate.assert_not_called()
            polls.append(seconds)
            if len(polls) == 3:
                fcntl.flock(holder, fcntl.LOCK_UN)

        with mock.patch.object(deployer, '_evaluate_candidate_gate_locked',
                               return_value={'ok': True}) as gate, \
                mock.patch.object(deploy_mod.time, 'monotonic', lambda: next(clock)), \
                mock.patch.object(deploy_mod.time, 'sleep', release_after_polling):
            result = deployer.evaluate_candidate_gate(
                'a' * 40, lock_wait_seconds=deploy_mod.MERGE_GATE_LOCK_WAIT_SECONDS)
        self.assertEqual(polls, [1.0, 1.0, 1.0])
        self.assertEqual(result, {'ok': True})
        gate.assert_called_once_with('a' * 40, full_suite=False, extra_modules=(), scope_base=None,
                                     verified=None)

    def test_merge_gate_passes_its_lock_wait_through_to_the_transaction(self):
        from agentos import deploy as deploy_mod
        deployer = Deployer(self.config, run=mock.Mock())
        seen = []

        @contextmanager
        def recording(config, **kwargs):
            seen.append(kwargs)
            yield
        with mock.patch.object(deploy_mod, 'deployment_transaction', recording), \
                mock.patch.object(deployer, '_evaluate_candidate_gate_locked', return_value={'ok': True}):
            deployer.evaluate_candidate_gate('a' * 40, lock_wait_seconds=deploy_mod.MERGE_GATE_LOCK_WAIT_SECONDS)
            deployer.evaluate_candidate_gate('a' * 40)
        self.assertEqual(seen, [{'gate': True, 'wait_seconds': 2700.0}, {'gate': True, 'wait_seconds': 0.0}])

    def test_fly_hold_clears_only_for_complete_consistent_terminal_verdict(self):
        candidate = 'a' * 40
        complete = {'schema': 'agentos.gate-verdict.v1', 'complete': True,
                    'passed': True, 'fly_reconciliation_complete': True,
                    'failed_modules': [], 'wedged_modules': [], 'shard_status': []}
        cases = [({}, 0, False), ({'schema': 'agentos.gate-verdict.v1'}, 1, False),
                 ({k:v for k,v in complete.items() if k != 'complete'}, 0, False),
                 (complete, 1, False), (complete, 0, True),
                 ({**complete, 'passed': False}, 2, True)]
        for payload, code, settled in cases:
            deployer = Deployer(self.config)
            deployer._write_fly_gate_hold(None)  # every run below is a disposable fake
            self._stub_candidate_worktree(deployer, candidate)
            deployer._prepare_fly_gate = mock.Mock(return_value=(['--fly-app', 'app'], 'secret'))
            def run(argv, **kwargs):
                path = Path(argv[argv.index('--verdict-path') + 1])
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(json.dumps(payload))
                return subprocess.CompletedProcess(argv, code)
            deployer._run = run
            receipt = deployer.evaluate_candidate_gate(candidate, full_suite=True)
            self.assertEqual(deployer._fly_gate_hold()['pending'] is None, settled)
            self.assertEqual(receipt['result']['passed'], settled and code == 0)

    def test_fly_preparation_deferral_preserves_the_one_flake_rerun(self):
        candidate = 'a' * 40
        deployer = Deployer(self.config)
        data = deployer._attestation()
        data['failed_candidate'] = {'commit': candidate, 'detail': 'prior red', 'failed_at': 1,
                                   'failed_modules': ['test_alpha'], 'wedged_modules': []}
        deployer._write_attestation(data)
        self._stub_candidate_worktree(deployer, candidate)
        def red(argv, **kwargs):
            self._write_green_gate_verdict(argv)
            return subprocess.CompletedProcess(argv, 1)
        deployer._run = mock.Mock(side_effect=red)
        with mock.patch.object(deployer, 'validate_checkout', return_value='old'), \
                mock.patch.object(deployer, 'fetch_candidate', return_value=candidate), \
                mock.patch.object(deployer, '_changed_paths', return_value=[]), \
                mock.patch.object(deployer, 'active_planning_jobs', return_value=0), \
                mock.patch.object(deployer, 'port_owner', return_value=4242), \
                mock.patch.object(deployer, '_cached_gate_receipt', return_value=None), \
                mock.patch.object(deployer, '_candidate_gate_scope', return_value={
                    'kind': 'focused', 'modules': ['test_alpha'] * FLY_OFFLOAD_MODULES}), \
                mock.patch.object(deployer, '_prepare_fly_gate', side_effect=[FlyGateUnavailable('docker_storage_full'), ([], '')]):
            self.assertEqual(deployer.observe()['reason'], 'fly_gate_unavailable')
            self.assertNotIn('flake_rerun', deployer._attestation()['failed_candidate'])
            self.assertFalse((self.state / 'flake-rescues.json').exists())
            with self.assertRaises(DeployError):
                deployer.observe()
        self.assertEqual(deployer._run.call_count, 1)
        self.assertIn('flake_rerun', deployer._attestation()['failed_candidate'])

    def test_red_gate_verdict_is_embedded_in_failure_attestation(self):
        deployer = Deployer(self.config)

        def fake_git(*args, **_kwargs):
            if args[:3] == ("worktree", "add", "--quiet"):
                Path(args[-2]).mkdir(parents=True)
            elif args[:3] == ("worktree", "remove", "--force"):
                Path(args[-1]).rmdir()
            return subprocess.CompletedProcess([], 0, "", "")

        def output(*args, **_kwargs):
            if args[0] == "status":
                return ""
            if args[0] == "show":
                return "tree"
            return "abc"

        def red_gate(argv, **_kwargs):
            path = Path(argv[argv.index("--verdict-path") + 1])
            path.parent.mkdir(parents=True)
            path.write_text(json.dumps({
                "schema": "agentos.gate-verdict.v1",
                "passed": False,
                "failed_modules": ["test_alpha"],
                "wedged_modules": ["test_beta"],
                "failing_tests": [],
                "shard_status": [],
            }))
            return subprocess.CompletedProcess(argv, 1, "", "")

        deployer.git = mock.Mock(side_effect=fake_git)
        deployer._output = mock.Mock(side_effect=output)
        deployer._run = mock.Mock(side_effect=red_gate)
        with self.assertRaisesRegex(
                DeployError, "continuous-deploy.error.log") as raised:
            deployer.gate_candidate("abc")
        deployer._record_candidate_failure("abc", raised.exception)
        failure = json.loads(
            self.config.deployment_file.read_text())["failed_candidate"]
        self.assertEqual(failure["failed_modules"], ["test_alpha"])
        self.assertEqual(failure["wedged_modules"], ["test_beta"])
        self.assertNotIn(
            "see continuous-deploy.log",
            (ROOT / "agentos/deploy.py").read_text(),
        )

    def test_red_gate_receipt_keeps_a_bounded_failure_output_tail(self):
        """Re-arm and correction read which files a red names from this tail."""
        deployer = Deployer(self.config)
        self._stub_candidate_worktree(deployer, "abc")
        old, new = "o" * 500, "n" * 2000
        failures = [
            {"module": "tests.test_alpha", "test": "tests.test_alpha.T.test_a", "evidence": old + new},
            {"module": "tests.test_beta", "test": "tests.test_beta.T.test_b", "evidence": "See diagnostics_artifact"},
            *({"module": "tests.test_gamma", "test": f"tests.test_gamma.T.test_{index}",
               "evidence": f"{index}" * 2500} for index in range(5)),
        ]

        def red_gate(argv, **_kwargs):
            self._write_green_gate_verdict(argv)
            path = Path(argv[argv.index("--verdict-path") + 1])
            verdict = json.loads(path.read_text())
            verdict.update(passed=False, failed_modules=["tests.test_alpha", "tests.test_gamma"],
                           failing_tests=[row["test"] for row in failures], failures=failures)
            path.write_text(json.dumps(verdict))
            return subprocess.CompletedProcess(argv, 1, "", "")

        deployer._run = mock.Mock(side_effect=red_gate)
        with self.assertRaises(DeployError) as raised:
            deployer.gate_candidate("abc")
        rows = raised.exception.gate_receipt["result"]["failure_output"]
        self.assertEqual(rows[0], {"test": "tests.test_alpha.T.test_a", "module": "tests.test_alpha",
                                   "output_tail": new})
        self.assertNotIn("tests.test_beta.T.test_b", [row["test"] for row in rows])
        self.assertEqual([len(row["output_tail"]) for row in rows], [2000, 2000, 2000, 2000])
        self.assertEqual(rows[-1]["output_tail"], "2" * 2000)
        stored = json.loads((self.state / "verification-evidence" / "deploy" / "abc.json").read_text())
        self.assertEqual(stored["result"]["failure_output"], rows)

    def test_candidate_gate_refuses_post_gate_content_drift(self):
        deployer = Deployer(self.config)
        def fake_git(*args, **_kwargs):
            if args[:3] == ("worktree", "add", "--quiet"):
                Path(args[-2]).mkdir(parents=True)
            elif args[:3] == ("worktree", "remove", "--force"):
                Path(args[-1]).rmdir()
            return subprocess.CompletedProcess([], 0, "", "")
        statuses = iter(["", " M changed"])
        def output(*args, **_kwargs):
            if args[0] == "status":
                return next(statuses)
            if args[0] == "show":
                return "tree"
            return "abc"
        deployer.git = mock.Mock(side_effect=fake_git)
        deployer._output = mock.Mock(side_effect=output)
        deployer._run = mock.Mock(
            return_value=subprocess.CompletedProcess([], 0, "green", ""))
        with self.assertRaisesRegex(DeployError, "dirty after gate"):
            deployer.gate_candidate("abc")
        self.assertFalse(
            (self.state / "verification-evidence" / "deploy"
             / "abc.json").exists())

    def test_non_owned_or_dirty_checkout_refuses_before_fetch(self):
        wrong = DeployConfig(
            self.state.parent / "human", self.python, self.state)
        with self.assertRaisesRegex(DeployError, "dedicated state-root"):
            Deployer(wrong).validate_checkout()
        deployer = Deployer(self.config)
        detached = subprocess.CompletedProcess([], 1, "", "")
        def output(*args, cwd=None):
            if args == ("rev-parse", "--show-toplevel"):
                return str(cwd or self.repo)
            if args == (
                    "rev-parse", "--path-format=absolute",
                    "--git-common-dir"):
                return str(Path(self.temp.name) / "common")
            if args == ("remote", "get-url", "origin"):
                return "repo-url"
            if args[0] == "status":
                return "!! ignored.cache"
            return "a" * 40
        with mock.patch.object(
                deployer, "_output", side_effect=output), \
                mock.patch.object(deployer, "git", return_value=detached):
            with self.assertRaisesRegex(DeployError, "dirty"):
                deployer.validate_checkout()

    def test_attestation_drift_refuses_before_candidate_fetch(self):
        deployer = Deployer(self.config)
        detached = subprocess.CompletedProcess([], 1, "", "")
        values = {"head": "b" * 40, "remote": "repo-url"}
        def output(*args, cwd=None):
            if args == ("rev-parse", "--show-toplevel"):
                return str(cwd or self.repo)
            if args == (
                    "rev-parse", "--path-format=absolute",
                    "--git-common-dir"):
                return str(Path(self.temp.name) / "common")
            if args == ("remote", "get-url", "origin"):
                return values["remote"]
            if args[0] == "status":
                return ""
            return values["head"]
        with mock.patch.object(deployer, "_output", side_effect=output), \
                mock.patch.object(deployer, "git", return_value=detached), \
                mock.patch.object(
                    deployer, "fetch_candidate",
                    return_value="a" * 40) as fetch:
            with self.assertRaisesRegex(DeployError, "attestation says"):
                deployer.observe()
            fetch.assert_not_called()
            values["head"] = "a" * 40
            values["remote"] = "replaced-url"
            with self.assertRaisesRegex(DeployError, "remote identity"):
                deployer.observe()
            fetch.assert_not_called()

    def test_diverged_remote_refuses(self):
        deployer = Deployer(self.config)
        cp = subprocess.CompletedProcess([], 1, "", "")
        with mock.patch.object(deployer, "git", return_value=cp), \
             mock.patch.object(deployer, "_output", side_effect=["new", "old"]):
            with self.assertRaisesRegex(DeployError, "does not fast-forward"):
                deployer.fetch_candidate()

    def test_candidate_reads_the_tracking_ref_never_fetch_head(self):
        # FETCH_HEAD is one shared mutable file across the parent checkout
        # and every sibling worktree; a concurrent fetch anywhere clobbers
        # it (2026-07-27: hours of "unchanged" on a stale commit). The
        # namespaced remote-tracking ref converges instead.
        deployer = Deployer(self.config)
        cp = subprocess.CompletedProcess([], 0, "", "")
        reads = []
        def output(*args, **kwargs):
            reads.append(args)
            return "same"
        with mock.patch.object(deployer, "git", return_value=cp), \
             mock.patch.object(deployer, "_output", side_effect=output):
            deployer.fetch_candidate()
        self.assertIn(
            ("rev-parse",
             f"refs/remotes/{self.config.remote}/{self.config.branch}"),
            reads)
        self.assertNotIn(("rev-parse", "FETCH_HEAD"), reads)

    def test_red_gate_never_changes_checkout_or_server(self):
        class Red(Deployer):
            def validate_checkout(self): return "old"
            def fetch_candidate(self): return "new"
            def active_planning_jobs(self): return 0
            def gate_candidate(self, candidate): raise DeployError("candidate gate failed")
            def stop_owner(self, pid): self.fail = True
        deployer = Red(self.config)
        with mock.patch(
                "agentos.deploy.policy_mod.fast_path_enabled",
                return_value=False):
            with self.assertRaisesRegex(DeployError, "gate failed"):
                deployer.observe()
        self.assertFalse(hasattr(deployer, "fail"))
        failure = json.loads(
            self.config.deployment_file.read_text())["failed_candidate"]
        self.assertEqual(failure["commit"], "new")
        self.assertIn("gate failed", failure["detail"])
        self.assertNotIn("failed_modules", failure)
        self.assertNotIn("wedged_modules", failure)

    def test_same_red_candidate_waits_for_a_new_commit(self):
        state = json.loads(self.config.deployment_file.read_text())
        state["failed_candidate"] = {
            "commit": "new",
            "detail": "candidate gate failed: assertion",
            "failed_at": 123.0,
            "failed_modules": ["test_alpha"],
        }
        self.config.deployment_file.write_text(json.dumps(state))

        class Suppressed(Deployer):
            def validate_checkout(self): return "old"
            def fetch_candidate(self): return "new"
            def gate_candidate(self, candidate):
                raise AssertionError("same candidate must not be re-gated")

        result = Suppressed(self.config).observe()
        self.assertEqual(result, {
            "status": "deferred",
            "reason": "candidate_gate_failed",
            "commit": "new",
            "failed_at": 123.0,
            "detail": "candidate gate failed: assertion",
            "failed_modules": ["test_alpha"],
            "retry": "new_commit",
        })

    def test_disjoint_red_is_regated_exactly_once(self):
        # P1.D-lite (owner decision #1 = yes): a red whose failed modules
        # are provably disjoint from the change earns ONE re-gate of the
        # identical tree; a second red parks with the marker preserved.
        state = json.loads(self.config.deployment_file.read_text())
        state["failed_candidate"] = {
            "commit": "new", "detail": "gate exited 1", "failed_at": 123.0,
            "failed_modules": ["test_alpha"], "wedged_modules": [],
        }
        self.config.deployment_file.write_text(json.dumps(state))
        calls = []

        class Rerun(Deployer):
            def validate_checkout(self): return "old"
            def fetch_candidate(self): return "new"
            def active_planning_jobs(self): return 0
            def _changed_paths(self, previous, candidate):
                return ["tests/test_beta.py", "corpus/notes/x.md"]
            def gate_candidate(self, candidate):
                calls.append(candidate)
                self._begin_gate_execution(candidate)
                raise DeployError("still red on rerun")

        deployer = Rerun(self.config)
        self._observe_once_still_red(deployer)
        self.assertEqual(calls, ["new"])
        failure = json.loads(
            self.config.deployment_file.read_text())["failed_candidate"]
        self.assertEqual(
            failure["flake_rerun"]["rescued_modules"], ["test_alpha"])
        self.assertIn("still red", failure["detail"])
        history = json.loads(
            (self.state / "flake-rescues.json").read_text())
        self.assertEqual(history[-1]["rescued_modules"], ["test_alpha"])
        self.assertEqual(history[-1]["candidate"], "new")

        # Second observe: the marker forbids another rerun, forever.
        result = Rerun(self.config).observe()
        self.assertEqual(result["status"], "deferred")
        self.assertEqual(result["retry"], "new_commit")
        self.assertEqual(
            result["flake_rerun"]["rescued_modules"], ["test_alpha"])
        self.assertEqual(calls, ["new"])

    def test_red_receipt_does_not_block_recorded_flake_rerun(self):
        # #1168 finding 28: a cached gate receipt on disk is the gate's own
        # record of its last run, not proof of anything. A red receipt left
        # behind by the failing run must not raise and abort the cycle that
        # just recorded this candidate's one-shot flake rerun.
        candidate = "new"
        state = json.loads(self.config.deployment_file.read_text())
        state["failed_candidate"] = {
            "commit": candidate, "detail": "gate exited 1", "failed_at": 123.0,
            "failed_modules": ["test_alpha"], "wedged_modules": ["test_alpha"],
        }
        self.config.deployment_file.write_text(json.dumps(state))

        tree = "t" * 40
        evidence = self.state / "verification-evidence" / "deploy"
        evidence.mkdir(parents=True)
        (evidence / f"{candidate}.json").write_text(json.dumps({
            "schema": "agentos.deploy-gate-receipt.v1",
            "binding": {"head_commit": candidate, "tree": tree},
            "result": {"passed": False, "exit_code": 2},
        }))
        calls = []

        class Rerun(Deployer):
            def validate_checkout(self): return "old"
            def fetch_candidate(self): return candidate
            def active_planning_jobs(self): return 0
            def _output(self, *args, **kwargs):
                if args[:3] == ("show", "-s", "--format=%T"):
                    return tree
                return super()._output(*args, **kwargs)
            def gate_candidate(self, value):
                calls.append(value)
                self._begin_gate_execution(value)
                raise DeployError("still red on rerun")

        deployer = Rerun(self.config)
        self._observe_once_still_red(deployer)
        self.assertEqual(calls, [candidate])
        failure = json.loads(
            self.config.deployment_file.read_text())["failed_candidate"]
        self.assertEqual(
            failure["flake_rerun"]["rescued_modules"], ["test_alpha"])

    def test_only_pure_first_wedge_earns_path_neutral_rerun(self):
        pure = {
            "failed_modules": ["test_alpha", "test_beta"],
            "wedged_modules": ["test_beta", "test_alpha"],
        }
        deployer = Deployer(self.config)
        with mock.patch.object(
                deployer, "_changed_paths",
                side_effect=AssertionError("wedge must be path-neutral")):
            self.assertEqual(
                deployer._flake_rerun_rescues("old", "new", pure),
                ["test_alpha", "test_beta"],
            )
            for denied in (
                {**pure, "failed_modules": ["test_alpha", "test_beta",
                                              "test_real_failure"]},
                {**pure, "flake_rerun": {"at": 1.0}},
                {**pure, "wedged_modules": "test_alpha"},
            ):
                self.assertIsNone(
                    deployer._flake_rerun_rescues("old", "new", denied))

    def test_retryable_outage_red_earns_one_rerun(self):
        outage = {
            "failed_modules": [], "wedged_modules": ["test_beta", "test_alpha"],
            "infrastructure_blockers": [
                {"reason": "mac_gate_unavailable", "retryable": True}],
        }
        deployer = Deployer(self.config)
        with mock.patch.object(
                deployer, "_changed_paths",
                side_effect=AssertionError("an outage must be path-neutral")):
            self.assertEqual(
                deployer._flake_rerun_rescues("old", "new", outage),
                ["test_alpha", "test_beta"])
            for denied in (
                {**outage, "flake_rerun": {"at": 1.0}},
                {**outage, "infrastructure_blockers": []},
                {**outage, "infrastructure_blockers": [
                    {"reason": "mac_gate_unavailable", "retryable": True},
                    {"reason": "fly_gate_outcome_unobserved", "retryable": False}]},
                {**outage, "wedged_modules": []},
            ):
                self.assertIsNone(
                    deployer._flake_rerun_rescues("old", "new", denied))

    def test_overlapping_red_stays_parked(self):
        state = json.loads(self.config.deployment_file.read_text())
        state["failed_candidate"] = {
            "commit": "new", "detail": "gate exited 1", "failed_at": 123.0,
            "failed_modules": ["test_beta"], "wedged_modules": [],
        }
        self.config.deployment_file.write_text(json.dumps(state))

        class Overlap(Deployer):
            def validate_checkout(self): return "old"
            def fetch_candidate(self): return "new"
            def _changed_paths(self, previous, candidate):
                return ["tests/test_beta.py"]
            def gate_candidate(self, candidate):
                raise AssertionError("overlapping red must not re-gate")

        result = Overlap(self.config).observe()
        self.assertEqual(result["status"], "deferred")
        self.assertNotIn("flake_rerun", result)

    def _assert_park_without_rerun(self, failed_modules,
                                   changed_path="tests/test_beta.py"):
        """A candidate touching an implicated module must park, not re-gate."""
        state = json.loads(self.config.deployment_file.read_text())
        state["failed_candidate"] = {
            "commit": "new", "detail": "gate exited 1", "failed_at": 123.0,
            "failed_modules": failed_modules, "wedged_modules": [],
        }
        self.config.deployment_file.write_text(json.dumps(state))

        class Parked(Deployer):
            def validate_checkout(self): return "old"
            def fetch_candidate(self): return "new"
            def _changed_paths(self, previous, candidate):
                return [changed_path]
            def gate_candidate(self, candidate):
                raise AssertionError(
                    "an implicated fixture module must not re-gate")

        result = Parked(self.config).observe()
        self.assertEqual(result["status"], "deferred")
        self.assertNotIn("flake_rerun", result)

    def test_mixed_fixture_error_attribution_parks_the_implicated_module(self):
        """A candidate that changed the module whose setUpModule broke a red
        Fly group must be parked, not automatically retried -- whether the
        gate's attribution resolved the fixture-error id directly, or fell
        back to conservatively implicating the whole group because some id
        in it could not be resolved."""
        gate = load_test_gate()
        from agentos.runner.fly_gate import FlyGateConfig, FlyGateResult, ShardVerdict

        for evidence, label in (
            (('tests.test_alpha.AlphaCase.test_assert', 'tests.test_beta'),
             'resolved fixture-error id'),
            (('tests.test_alpha.AlphaCase.test_assert', 'tests.test_beta',
              'an id this parser cannot place'),
             'unresolved id conservatively implicates the group'),
        ):
            with self.subTest(label=label):
                verdict = ShardVerdict(
                    shard=1, modules=('test_alpha', 'test_beta'), passed=False,
                    source='fly', evidence=evidence)
                remote_result = FlyGateResult(passed=False, verdicts=[verdict])
                config = FlyGateConfig(
                    'a' * 40, 'registry/image@sha256:' + 'b' * 64, 'app', 'sjc')
                with tempfile.TemporaryDirectory() as directory, \
                        mock.patch('sys.stderr', io.StringIO()), \
                        mock.patch('sys.stdout', io.StringIO()):
                    verdict_path = Path(directory) / 'offloaded.json'
                    with mock.patch(
                            'agentos.runner.fly_gate.run_fly_gate',
                            return_value=remote_result), \
                            mock.patch('agentos.runner.fly_gate.FlyCliTransport'):
                        gate._run_offloaded_gate(
                            config=config, token='',
                            shards=(('test_alpha', 'test_beta'),) + ((),) * 9,
                            python='unused', verdict_path=verdict_path)
                    recorded = json.loads(verdict_path.read_text())
                self.assertEqual(
                    recorded['failed_modules'], ['test_alpha', 'test_beta'])
                self._assert_park_without_rerun(recorded['failed_modules'])

    def test_local_mixed_fixture_error_attribution_parks_the_implicated_module(self):
        """The same scenario as above, produced by the LOCAL (non-Fly)
        run_gate path: an ordinary assertion in alpha alongside a beta
        fixture failure the parser cannot place directly. A candidate
        changing the implicated beta module must park rather than
        automatically retry -- the shared conservative rule must apply to
        both execution paths."""
        gate = load_test_gate()
        output = (
            "FAIL: test_thing (tests.test_alpha.AlphaCase.test_assert)\n"
            "ERROR: tests.test_beta "
            "(unittest.loader._FailedTest.tests.test_beta)\n"
        )

        def popen(command, **kwargs):
            process = GateProcess(command, returncode=1, output=output)
            kwargs["stdout"].write(process.output.encode())
            kwargs["stdout"].flush()
            return process

        lanes = (("test_alpha", "test_beta"),) + ((),) * 9
        with tempfile.TemporaryDirectory() as directory, \
                mock.patch('sys.stderr', io.StringIO()), \
                mock.patch('sys.stdout', io.StringIO()):
            verdict_path = Path(directory) / 'canonical.json'
            gate.run_gate(
                modules=["test_alpha", "test_beta"], popen=popen,
                lane_map=lanes, verdict_path=verdict_path)
            recorded = json.loads(verdict_path.read_text())
        self.assertEqual(
            recorded['failed_modules'], ['test_alpha', 'test_beta'])
        self._assert_park_without_rerun(recorded['failed_modules'])

    def test_complete_evidence_with_any_implicated_module_denies_rerun(self):
        # Complete-evidence regression: now that a red gate reports EVERY
        # failed shard (no sibling fail-fast), the recorded failure set can
        # contain both an unrelated module and a candidate-implicated one.
        # A single overlapping module must deny the identical-tree flake
        # rerun even though a censored list holding only the unrelated
        # module would have allowed it.
        state = json.loads(self.config.deployment_file.read_text())
        state["failed_candidate"] = {
            "commit": "new", "detail": "gate exited 1", "failed_at": 123.0,
            "failed_modules": ["test_alpha", "test_beta"],
            "wedged_modules": [],
        }
        self.config.deployment_file.write_text(json.dumps(state))

        class Mixed(Deployer):
            def validate_checkout(self): return "old"
            def fetch_candidate(self): return "new"
            def _changed_paths(self, previous, candidate):
                return ["tests/test_beta.py", "corpus/notes/x.md"]
            def gate_candidate(self, candidate):
                raise AssertionError(
                    "a partially implicated red must not re-gate")

        result = Mixed(self.config).observe()
        self.assertEqual(result["status"], "deferred")
        self.assertNotIn("flake_rerun", result)

    def test_unmappable_or_wedged_red_stays_parked(self):
        base = json.loads(self.config.deployment_file.read_text())
        for failure in (
            {"commit": "new", "detail": "d", "failed_at": 1.0,
             "failed_modules": ["test_alpha"], "wedged_modules": [],
             "_changed": ["agentos/service.py"]},
            {"commit": "new", "detail": "d", "failed_at": 1.0,
             "failed_modules": ["test_alpha"], "wedged_modules": ["test_z"],
             "_changed": ["tests/test_beta.py"]},
        ):
            changed = failure.pop("_changed")
            state = dict(base)
            state["failed_candidate"] = failure
            self.config.deployment_file.write_text(json.dumps(state))

            class Parked(Deployer):
                def validate_checkout(self): return "old"
                def fetch_candidate(self): return "new"
                def _changed_paths(self, previous, candidate):
                    return changed
                def gate_candidate(self, candidate):
                    raise AssertionError("must not re-gate")

            result = Parked(self.config).observe()
            self.assertEqual(result["status"], "deferred")
            self.assertNotIn("flake_rerun", result)

    def test_flake_path_implications_fail_closed(self):
        self.assertEqual(
            Deployer._implicated_modules(
                ["tests/test_apns.py", "tools/slopcheck_baselines.json",
                 "AGENTS.md", "docs/design/ios-proof/current/manifest.json"]),
            {"test_apns", "test_structure_ratchet",
             "test_posture_consistency", "test_docs_consistency",
             "test_ios_theme"})
        self.assertIsNone(
            Deployer._implicated_modules(["agentos/server.py"]))
        self.assertIsNone(
            Deployer._implicated_modules(["tools/test_gate.py"]))
        self.assertEqual(
            Deployer._implicated_modules(["corpus/notes/a.md", "corpus/x.md"]),
            set())

    def test_green_candidate_receipt_is_reused_after_deferral(self):
        candidate = "b" * 40
        # samefile() needs both paths to exist, so don't rely on the host's /usr/bin/python3.
        python = self.state / "python3"
        python.touch()
        self.config = DeployConfig(self.repo, python, self.state)
        python_alias = self.state / "python-alias"
        python_alias.symlink_to(python)
        receipt = {
            "schema": "agentos.deploy-gate-receipt.v1",
            "binding": {
                "head_commit": candidate,
                "tree": candidate,
                "command": [str(python_alias), "-B", *GATE],
                "environment": "test-environment",
            },
            "result": {
                "passed": True, "exit_code": 0,
                "duration_seconds": 368.1,
            },
        }
        evidence = self.state / "verification-evidence" / "deploy"
        evidence.mkdir(parents=True)
        (evidence / f"{candidate}.json").write_text(json.dumps(receipt))

        class ReusesGreen(Deployer):
            validations = iter(["a" * 40, "a" * 40])

            def validate_checkout(self): return next(self.validations)
            def fetch_candidate(self): return candidate
            def active_planning_jobs(self): return 0
            def gate_candidate(self, value):
                raise AssertionError("green candidate must not be re-gated")
            def port_owner(self): return 111
            def service_environment(self): return {}
            def stop_owner(self, pid): pass
            def start_service(self): return Process()
            def prove(self, process): pass
            def record(self, commit): self.recorded = commit
            def discard_candidate_stage(self, commit): pass
            def git(self, *args, **kwargs):
                return subprocess.CompletedProcess(args, 0, "", "")
            def _output(self, *args, **kwargs): return candidate

        with mock.patch(
                "agentos.deploy.policy_mod.fast_path_enabled",
                return_value=True):
            result = ReusesGreen(self.config).observe()
        self.assertEqual(result["status"], "deployed")
        self.assertEqual(result["commit"], candidate)
        self.assertEqual(result["gate"], {**receipt["result"], "assurance": result["gate"]["assurance"]})

    def test_cached_receipt_rejects_changed_executable_arguments_or_binding(self):
        candidate = "b" * 40
        other_python = self.state / "other-python"
        other_python.write_text("not the configured executable")
        alias = self.state / "python-alias"
        alias.symlink_to(self.python)
        evidence = self.state / "verification-evidence" / "deploy"
        evidence.mkdir(parents=True)
        receipt_path = evidence / f"{candidate}.json"
        deployer = Deployer(self.config)
        deployer._output = mock.Mock(return_value="candidate-tree")
        cases = [
            {"command": [str(other_python), "-B", *GATE]},
            {"command": [str(self.state / "missing-python"), "-B", *GATE]},
            {"command": ["python-alias", "-B", *GATE]},
            {"command": [str(alias), "-I", *GATE]},
            {"command": [str(alias), "-B", *GATE, "--gate-module", "test_alpha"]},
            {"command": [str(alias), "-B", "tools/other_gate.py"]},
            {"command": []}, {"command": None},
            {"command": "python -B tools/test_gate.py"},
            {"command": [None, "-B", *GATE]},
            {"head_commit": "c" * 40}, {"tree": "wrong-tree"},
        ]
        for changes in cases:
            receipt = {
                "schema": "agentos.deploy-gate-receipt.v1",
                "binding": {
                    "head_commit": candidate, "tree": "candidate-tree",
                    "command": [str(alias), "-B", *GATE],
                    "environment": "test-environment",
                },
                "result": {"passed": True, "exit_code": 0},
            }
            for key, value in changes.items():
                section = "result" if key in ("passed", "exit_code") else "binding"
                receipt[section][key] = value
            receipt_path.write_text(json.dumps(receipt))
            with self.subTest(changes=changes), \
                    self.assertRaisesRegex(DeployError, "cached.*invalid"):
                deployer._cached_gate_receipt(candidate)

    def test_cached_receipt_with_red_result_returns_none_without_raising(self):
        # #1168 finding 28: a red result is the gate's own record of a
        # failure, not proof of anything — it must not abort the cycle
        # that holds a recorded flake rerun. Only a malformed receipt
        # (wrong schema, binding, or tree) still raises.
        candidate = "b" * 40
        evidence = self.state / "verification-evidence" / "deploy"
        evidence.mkdir(parents=True)
        receipt_path = evidence / f"{candidate}.json"
        deployer = Deployer(self.config)
        deployer._output = mock.Mock(return_value="candidate-tree")
        for changes in ({"passed": False}, {"exit_code": 1}):
            receipt = {
                "schema": "agentos.deploy-gate-receipt.v1",
                "binding": {"head_commit": candidate, "tree": "candidate-tree"},
                "result": {"passed": True, "exit_code": 0, **changes},
            }
            receipt_path.write_text(json.dumps(receipt))
            with self.subTest(changes=changes):
                self.assertIsNone(deployer._cached_gate_receipt(candidate))

    def test_impacted_receipt_is_not_reused_from_a_different_base(self):
        candidate = "b" * 40
        receipt = {
            "schema": "agentos.deploy-gate-receipt.v1",
            "binding": {
                "head_commit": candidate,
                "tree": "candidate-tree",
                "command": [
                    str(self.python), "-B", *GATE,
                    "--gate-module", "test_alpha",
                    "--gate-module", "test_structure_ratchet",
                ],
            },
            "result": {
                "passed": True,
                "exit_code": 0,
                "gate_scope": {
                    "kind": "focused",
                    "base_commit": "a" * 40,
                    "modules": ["test_alpha", "test_structure_ratchet"],
                },
            },
        }
        evidence = self.state / "verification-evidence" / "deploy"
        evidence.mkdir(parents=True)
        (evidence / f"{candidate}.json").write_text(json.dumps(receipt))
        deployer = Deployer(self.config)
        deployer._output = mock.Mock(side_effect=[
            "candidate-tree", "c" * 40,
        ])

        self.assertIsNone(deployer._cached_gate_receipt(candidate))

    LANDING_SELECTION = ["test_alpha", "test_beta", "tools/example_proof.py"]

    def _landing_gated_deployer(self, candidate, *, covered, tree="tree", head=None,
                                passed=True, exit_code=0, push_code=0):
        """A deployer whose focused selection is LANDING_SELECTION, with a
        landing receipt recorded for the candidate under the given binding."""
        self.enterContext(mock.patch("agentos.release_checks.gate_contract_identity", return_value="fixture-contract"))
        verdict = {"passed": passed, "complete": True, "executed_checks": covered, "required_checks": self.LANDING_SELECTION,
                   "checks": [{"checks": covered, "exit_code": exit_code, "incomplete": False}],
                   "deferred_checks": [name for name in self.LANDING_SELECTION if name not in covered],
                   "failed_modules": [] if passed else ["test_alpha"], "wedged_modules": []}
        landing_receipt_path(self.state, candidate).unlink(missing_ok=True)
        attempt = record_landing_receipt(self.state, candidate=head or candidate, tree=tree, base_commit="a" * 40,
                               verdict=verdict, exit_code=exit_code, python=self.python)
        record_landing_push(self.state, candidate=head or candidate, tree=tree,
                            record_id=attempt["record_id"], exit_code=push_code)
        deployer = Deployer(self.config)
        self._stub_candidate_worktree(deployer, candidate)
        deployer._prepare_fly_gate = mock.Mock(side_effect=AssertionError("unexpected Fly build"))
        deployer._candidate_gate_scope = lambda worktree, base, value: {
            "kind": "focused", "reason": "fixture", "base_commit": base,
            "modules": list(self.LANDING_SELECTION)}
        runs = []
        def run(argv, **kwargs):
            runs.append(list(argv))
            self._write_green_gate_verdict(argv)
            return subprocess.CompletedProcess(argv, 0)
        deployer._run = run
        return deployer, runs

    @staticmethod
    def _gate_modules(argv):
        return [argv[index + 1] for index, item in enumerate(argv) if item == "--gate-module"]

    def test_landing_receipt_narrows_the_deploy_gate_to_uncovered_checks(self):
        candidate = "b" * 40
        deployer, runs = self._landing_gated_deployer(candidate, covered=["test_alpha", "test_beta"])
        receipt = deployer.evaluate_candidate_gate(candidate)
        self.assertTrue(receipt["result"]["passed"])
        self.assertEqual(len(runs), 1)
        self.assertEqual(self._gate_modules(runs[0]), ["tools/example_proof.py"])
        self.assertEqual(receipt["result"]["gate_scope"]["modules"], self.LANDING_SELECTION)
        self.assertEqual(receipt["landing_coverage"]["covered_checks"], ["test_alpha", "test_beta"])
        self.assertEqual(receipt["landing_coverage"]["executed_checks"], ["tools/example_proof.py"])
        self.assertFalse(receipt["landing_coverage"]["complete"])
        self.assertEqual(receipt["deployment_timing"]["gate_execution"], "fresh")
        self.assertEqual(receipt["binding"]["command"],
                         [str(self.python), "-B", *GATE, "--gate-module", "tools/example_proof.py"])
        # The narrowed receipt stays reusable by the next cycle on the same base.
        self.assertEqual(deployer._cached_gate_receipt(candidate)["result"], receipt["result"])

    def test_landing_receipt_covering_every_check_still_runs_deploy_smoke(self):
        candidate = "b" * 40
        deployer, runs = self._landing_gated_deployer(
            candidate, covered=[*self.LANDING_SELECTION, *SMOKE_CHECKS])
        receipt = deployer.evaluate_candidate_gate(candidate)
        self.assertEqual(len(runs), 1)
        self.assertEqual(self._gate_modules(runs[0]), [])
        self.assertTrue(receipt["result"]["passed"])
        self.assertEqual(receipt["result"]["exit_code"], 0)
        self.assertFalse(receipt["landing_coverage"]["complete"])
        self.assertEqual(receipt["landing_coverage"]["executed_checks"], [])
        self.assertEqual(receipt["deployment_timing"]["gate_execution"], "fresh")
        self.assertEqual(receipt["binding"]["command"], [str(self.python), "-B", *GATE])
        self.assertEqual(deployer._cached_gate_receipt(candidate)["result"], receipt["result"])

    def test_landing_receipt_bound_to_another_tree_candidate_or_red_is_not_used(self):
        candidate = "b" * 40
        everything = [*self.LANDING_SELECTION, *SMOKE_CHECKS]
        for case in ({"tree": "other-tree"}, {"head": "c" * 40}, {"passed": False}, {"exit_code": 1}, {"push_code": 1}):
            with self.subTest(case=case):
                deployer, runs = self._landing_gated_deployer(candidate, covered=everything, **case)
                receipt = deployer.evaluate_candidate_gate(candidate)
                self.assertTrue(receipt["result"]["passed"])
                self.assertEqual(len(runs), 1)
                self.assertEqual(self._gate_modules(runs[0]), self.LANDING_SELECTION)
                self.assertNotIn("landing_coverage", receipt)
                self.assertEqual(receipt["deployment_timing"]["gate_execution"], "fresh")

    def test_deploy_gate_red_is_never_erased_by_landing_coverage(self):
        candidate = "b" * 40
        deployer, runs = self._landing_gated_deployer(
            candidate, covered=[*self.LANDING_SELECTION, *SMOKE_CHECKS])
        evidence = self.state / "verification-evidence" / "deploy"
        evidence.mkdir(parents=True, exist_ok=True)
        (evidence / f"{candidate}.json").write_text(json.dumps({
            "schema": "agentos.deploy-gate-receipt.v1",
            "binding": {"head_commit": candidate, "tree": "tree"},
            "result": {"passed": False, "exit_code": 2, "failed_modules": ["test_alpha"]}}))
        receipt = deployer.evaluate_candidate_gate(candidate)
        self.assertEqual(len(runs), 1)
        self.assertEqual(self._gate_modules(runs[0]), self.LANDING_SELECTION)
        self.assertNotIn("landing_coverage", receipt)

    def test_cached_narrowed_deploy_receipt_requires_the_immutable_landing_record(self):
        candidate = "b" * 40
        deployer, _runs = self._landing_gated_deployer(candidate, covered=self.LANDING_SELECTION)
        deployer.evaluate_candidate_gate(candidate)
        path = landing_receipt_path(self.state, candidate).with_name("release-record.json")
        path.unlink()
        self.assertIsNone(deployer._cached_gate_receipt(candidate))

    def test_cached_receipt_rejects_landing_coverage_that_does_not_close_the_selection(self):
        candidate = "b" * 40
        evidence = self.state / "verification-evidence" / "deploy"
        evidence.mkdir(parents=True)
        deployer = Deployer(self.config)
        deployer._output = mock.Mock(return_value="candidate-tree")
        for coverage in ({"covered_checks": ["test_alpha"], "executed_checks": []},
                         {"covered_checks": ["test_alpha", "test_beta"], "executed_checks": ["test_other"]},
                         {"covered_checks": "test_alpha", "executed_checks": ["test_beta"]},
                         "not-a-mapping"):
            receipt = {
                "schema": "agentos.deploy-gate-receipt.v1",
                "binding": {"head_commit": candidate, "tree": "candidate-tree",
                            "command": [str(self.python), "-B", *GATE], "environment": "test-environment"},
                "result": {"passed": True, "exit_code": 0, "gate_scope": {
                    "kind": "focused", "base_commit": "candidate-tree",
                    "modules": ["test_alpha", "test_beta"]}},
                "landing_coverage": coverage,
            }
            (evidence / f"{candidate}.json").write_text(json.dumps(receipt))
            with self.subTest(coverage=coverage), self.assertRaisesRegex(DeployError, "cached.*invalid"):
                deployer._cached_gate_receipt(candidate)

    def test_invalid_cached_green_receipt_fails_without_regating(self):
        candidate = "b" * 40
        evidence = self.state / "verification-evidence" / "deploy"
        evidence.mkdir(parents=True)
        (evidence / f"{candidate}.json").write_text('{"schema":"wrong"}')

        class RefusesRepeat(Deployer):
            def validate_checkout(self): return "a" * 40
            def fetch_candidate(self): return candidate
            def active_planning_jobs(self): return 0
            def gate_candidate(self, value):
                raise AssertionError("invalid evidence must not cause a do-over")

        with self.assertRaisesRegex(DeployError, "cached.*invalid"):
            RefusesRepeat(self.config).observe()

    def test_fast_mode_still_gates_candidates(self):
        class Fast(Deployer):
            validations = iter(["old", "old"])
            head = "old"
            def validate_checkout(self): return next(self.validations)
            def fetch_candidate(self): return "new"
            def active_planning_jobs(self): return 0
            gated = None
            def gate_candidate(self, candidate):
                self.gated = candidate
                return {
                    "schema": "agentos.deploy-gate-receipt.v1",
                    "binding": {"head_commit": candidate},
                    "result": {"passed": True, "tests": 1, "shards": 1},
                }
            def port_owner(self): return 111
            def service_environment(self): return {}
            def stop_owner(self, pid): pass
            def start_service(self): return Process()
            def prove(self, process): self.proved = True
            def record(self, commit): self.recorded = commit
            def discard_candidate_stage(self, candidate): pass
            def _output(self, *args, **kwargs):
                if args == ("rev-parse", "HEAD"):
                    return self.head
                if args[0] == "status":
                    return ""
                return super()._output(*args, **kwargs)
            def git(self, *args, **kwargs):
                if args[:2] == ("reset", "--hard"):
                    self.head = args[2]
                return subprocess.CompletedProcess([], 0, "", "")

        deployer = Fast(self.config)
        with mock.patch(
                "agentos.deploy.policy_mod.fast_path_enabled",
                return_value=True):
            result = deployer.observe()
        self.assertTrue(deployer.proved)
        self.assertEqual(deployer.recorded, "new")
        self.assertEqual(deployer.gated, "new",
                         "the gate must run even in fast mode")
        self.assertEqual(result["workflow_mode"], "fast")
        self.assertEqual(result["gate"],
                         {"passed": True, "tests": 1, "shards": 1,
                          "assurance": result["gate"]["assurance"]})

    def test_unchanged_and_deferred_returns_revalidate_checkout(self):
        class Terminal(Deployer):
            def __init__(self, config, kind):
                super().__init__(config)
                self.kind = kind
                self.validations = []
                self.gates = 0
            def validate_checkout(self):
                self.validations.append("validate")
                return "old"
            def fetch_candidate(self):
                return "old" if self.kind == "unchanged" else "new"
            def gate_candidate(self, candidate): self.gates += 1
            def active_planning_jobs(self):
                return int(self.kind == "planning")
            def planning_job_detail(self): return []
            def port_owner(self): return 111
        for kind in ("unchanged", "planning"):
            with self.subTest(kind=kind):
                deployer = Terminal(self.config, kind)
                result = deployer.observe()
                self.assertIn(result["status"], {"unchanged", "deferred"})
                self.assertEqual(deployer.validations, ["validate", "validate"])
                self.assertEqual(deployer.gates, 0)

        deployer = Terminal(self.config, "unchanged")
        deployer.validate_checkout = mock.Mock(
            side_effect=["old", "replaced"])
        with self.assertRaisesRegex(DeployError, "changed after candidate fetch"):
            deployer.observe()

    def test_unchanged_cycle_respawns_dead_serve(self):
        """An unchanged cycle with no port owner heals the dead serve instead
        of reporting unchanged forever (2026-07-28 outage: a killed serve was
        never respawned because unchanged short-circuited before any check)."""
        class Respawn(Deployer):
            def __init__(self, config):
                super().__init__(config)
                self.started = 0
                self.proved = []
                self.terminated = []
            def validate_checkout(self): return "old"
            def fetch_candidate(self): return "old"
            def discard_candidate_stage(self, candidate): pass
            def port_owner(self): return None
            def start_service(self):
                self.started += 1
                return SimpleNamespace(pid=4242)
            def prove(self, process): self.proved.append(process.pid)
            def terminate_candidate(self, process):
                self.terminated.append(process.pid)

        deployer = Respawn(self.config)
        result = deployer.observe()
        self.assertEqual(result["status"], "respawned")
        self.assertEqual(result["pid"], 4242)
        self.assertEqual((deployer.started, deployer.proved), (1, [4242]))
        self.assertEqual(deployer.terminated, [])

        # A respawn that cannot be proven is reaped and fails closed.
        failing = Respawn(self.config)
        failing.prove = mock.Mock(side_effect=RuntimeError("no readiness"))
        with self.assertRaisesRegex(DeployError, "serve respawn failed"):
            failing.observe()
        self.assertEqual(failing.terminated, [4242])

    def test_respawn_waits_for_the_next_tick_while_a_retry_holds_the_deploy_lock(self):
        deployer = Deployer(self.config)
        deployer.validate_checkout = lambda: "old"
        deployer.fetch_candidate = lambda: "old"
        deployer.discard_candidate_stage = lambda candidate: None
        deployer.port_owner = lambda: None
        deployer.start_service = mock.Mock()
        holder = os.open(self.config.transaction_lock, os.O_CREAT | os.O_RDWR, 0o600)
        self.addCleanup(os.close, holder)
        fcntl.flock(holder, fcntl.LOCK_SH | fcntl.LOCK_NB)  # fail, never hang, on a regression
        with deployment_transaction(self.config):
            result = deployer.observe()
        deferred = {"status": "deferred", "reason": "pipeline_retry_running", "commit": "old"}
        # The deferred cycle's own dead-serve heal waits on the same lock.
        self.assertEqual(result, {**deferred, "serve_respawn": deferred})
        deployer.start_service.assert_not_called()

    def test_deferred_cycle_respawns_dead_serve_on_the_proven_checkout(self):
        """A deferral for a new candidate still heals a dead serve on the
        proven checkout (2026-10-09: a pending commit plus a VERIFYING mission
        stranded by the dead serve kept the service down 30 minutes)."""
        class DeferredRespawn(Deployer):
            def __init__(self, config, owner):
                super().__init__(config)
                self.owner = owner
                self.started = 0
            def _observe(self):
                return {"status": "deferred", "reason": "verifying_reviewing_active",
                        "commit": "new"}
            def validate_checkout(self): return "old"
            def port_owner(self): return self.owner
            def start_service(self):
                self.started += 1
                return SimpleNamespace(pid=4343)
            def prove(self, process): pass

        dead = DeferredRespawn(self.config, None)
        result = dead.observe()
        self.assertEqual(result["reason"], "verifying_reviewing_active")
        self.assertEqual(result["serve_respawn"]["status"], "respawned")
        self.assertEqual(result["serve_respawn"]["commit"], "old")
        self.assertEqual(dead.started, 1)

        alive = DeferredRespawn(self.config, 777)
        result = alive.observe()
        self.assertNotIn("serve_respawn", result)
        self.assertEqual(alive.started, 0)

    def _target(self, value):
        path = self.state / "policy.json"
        if value is None:
            path.unlink(missing_ok=True)
        else:
            path.write_text(json.dumps({"deploy.target": value}))

    def _fly_core_cycle(self, deployer, fly, candidate, *, released="9" * 40, deliveries=None):
        """Point an already-stubbed deployer at the Fly core over the fakes.

        Native storage stays out: psycopg is unimportable, receipts and
        remote sync are recorded, and the in-flight delivery read answers
        from ``deliveries``. The pipeline drain must never be consulted.
        """
        self.enterContext(mock.patch.dict(sys.modules, {"psycopg": None}))
        self.enterContext(mock.patch.dict(os.environ, {"FLY_API_TOKEN": "ambient-token"}))
        os.environ.pop("AGENTOS_POSTGRES_CONFIG", None)
        self._target("fly-core")
        self.config.fly_api_token_file.write_text(fly.token + "\n")
        if released:
            data = json.loads(self.config.deployment_file.read_text())
            data["fly_core"] = {"deployed_commit": released, "image_digest": fly.PREVIOUS,
                                "machine_id": "e780"}
            self.config.deployment_file.write_text(json.dumps(data))
        clock = FakeClock()
        deployer._run, deployer._opener = fly, fly.open
        deployer._sleep, deployer._monotonic = clock.sleep, clock.monotonic
        stubbed = deployer.git.side_effect

        def git(*args, **kwargs):  # every snapshot holds the candidate's own Fly config
            if args[:3] == ("worktree", "remove", "--force"):
                if not Path(args[-1]).exists():
                    return subprocess.CompletedProcess([], 0, "", "")
                (Path(args[-1]) / FLY_CORE_CONFIG).unlink(missing_ok=True)
            result = stubbed(*args, **kwargs)
            if args[:3] == ("worktree", "add", "--quiet"):
                shutil.copy(ROOT / FLY_CORE_CONFIG, Path(args[-2]) / FLY_CORE_CONFIG)
            return result
        deployer.git = mock.Mock(side_effect=git)
        deployer.validate_checkout = lambda: "a" * 40
        deployer.fetch_candidate = lambda: candidate
        deployer.active_planning_jobs = lambda: 0
        untouched = AssertionError("the gate host's serve is not the Fly core's")
        deployer.port_owner = mock.Mock(side_effect=untouched)
        deployer.stop_owner = deployer.start_service = mock.Mock(side_effect=untouched)
        deployer.record_deploy_receipts = mock.Mock(return_value={"recorded": [], "skipped": []})
        deployer.sync_remote_checkouts = mock.Mock(return_value=[])
        answers = list(deliveries or [[]])

        def delivering(root, now, window):
            fly.calls.append(("delivering", [window], {}))
            return answers.pop(0)
        self.enterContext(mock.patch("agentos.storage.deploy_state.selected", lambda: True))
        self.enterContext(mock.patch("agentos.storage.deploy_state.delivering", delivering))
        self.enterContext(mock.patch(
            "agentos.deploy.await_verifying_reviewing_drain",
            mock.Mock(side_effect=AssertionError("the Fly core never drains pipelines"))))
        return deployer

    def _fly_core_deployer(self, fly, candidate="b" * 40, **kwargs):
        """A fresh cycle: no gate evidence or failure marker from a prior one."""
        shutil.rmtree(self.state / "verification-evidence", ignore_errors=True)
        data = json.loads(self.config.deployment_file.read_text())
        data.pop("failed_candidate", None)
        self.config.deployment_file.write_text(json.dumps(data))
        deployer = Deployer(self.config)
        self._stub_candidate_worktree(deployer, candidate)
        return self._fly_core_cycle(deployer, fly, candidate, **kwargs)

    def _assert_token_confined(self, fly, *outcomes):
        """The file token reaches only fly children's environments."""
        for key, argv, kwargs in fly.calls:
            self.assertNotIn(fly.token, json.dumps(argv))
            env = kwargs.get("env") or {}
            if argv and argv[0] == "fly":
                self.assertEqual((env["FLY_API_TOKEN"], key), (fly.token, key))
            else:
                self.assertNotIn("FLY_API_TOKEN", env, key)
        persisted = [self.config.deployment_file, *self.state.glob("fly-core-*.json")]
        for text in [*(path.read_text() for path in persisted), *map(str, outcomes)]:
            self.assertNotIn(fly.token, text)
            self.assertNotIn("ambient-token", text)

    def test_fly_core_release_builds_the_exact_candidate_then_updates_the_one_machine(self):
        candidate, fly = "b" * 40, FakeFlyCore()
        deployer = self._fly_core_deployer(fly, candidate)
        jammy = {key: value for key, value in json.loads(
            self.config.deployment_file.read_text()).items() if key != "fly_core"}
        result = deployer.observe()
        self.assertEqual(fly.keys(), ["gate", "machines", "auth", "build", "imagetools",
                                      "delivering", "deploy", "machines"])
        (_, build, built), = [call for call in fly.calls if call[0] == "build"]
        self.assertTrue(Path(built["cwd"]).name.startswith(candidate[:12] + "-"))
        self.assertIn(f"AGENTOS_BUILD_COMMIT={candidate}", build)
        self.assertEqual(build[build.index("--file") + 1], "containers/core/Dockerfile")
        self.assertIn("--push", build)
        (_, deploy, _), = [call for call in fly.calls if call[0] == "deploy"]
        self.assertEqual(deploy[deploy.index("--image") + 1], f"registry.fly.io/agentos-core@{fly.BUILT}")
        self.assertEqual(deploy[deploy.index("--strategy") + 1], "immediate")
        self.assertEqual(deploy[deploy.index("--config") + 1], "fly.core.toml")
        self.assertEqual(fly.machines, [{"id": "e780", "state": "started", "digest": fly.BUILT,
                                         "volume": "vol_core"}])
        self.assertEqual({key: result[key] for key in ("status", "target", "commit", "image_digest",
                                                       "machine_id", "volume")},
                         {"status": "deployed", "target": "fly-core", "commit": candidate,
                          "image_digest": fly.BUILT, "machine_id": "e780", "volume": "vol_core"})
        self.assertTrue(result["deployment_timing"]["complete"])
        attestation = json.loads(self.config.deployment_file.read_text())
        release = attestation.pop("fly_core")
        self.assertEqual(attestation, jammy)
        self.assertEqual({key: release[key] for key in ("deployed_commit", "image_digest", "machine_id")},
                         {"deployed_commit": candidate, "image_digest": fly.BUILT, "machine_id": "e780"})
        previous, receipt_commit, health = deployer.record_deploy_receipts.call_args.args
        self.assertEqual((previous, receipt_commit), ("9" * 40, candidate))
        self.assertEqual((health["commit"], health["image_digest"], health["machine_id"]),
                         (candidate, fly.BUILT, "e780"))
        deployer.sync_remote_checkouts.assert_called_once_with(candidate)
        deployer.port_owner.assert_not_called()
        self.assertEqual(list((self.state / "deploy-candidates").iterdir()), [])
        self._assert_token_confined(fly, result)

        calls = len(fly.calls)
        again = deployer.observe()
        self.assertEqual({key: again[key] for key in ("status", "target", "commit", "image_digest")},
                         {"status": "unchanged", "target": "fly-core", "commit": candidate,
                          "image_digest": fly.BUILT})
        self.assertEqual(len(fly.calls), calls)

    def test_fly_core_unchanged_detection_ignores_the_gate_hosts_jammy_commit(self):
        fly = FakeFlyCore()
        jammy = "a" * 40  # what this host's checkout already runs
        result = self._fly_core_deployer(fly, jammy, released=None).observe()
        self.assertEqual((result["status"], result["commit"]), ("deployed", jammy))
        self.assertIn("deploy", fly.keys())
        self.assertEqual(json.loads(self.config.deployment_file.read_text())["fly_core"]["deployed_commit"],
                         jammy)

    def test_fly_core_red_gate_or_unsafe_machine_never_activates(self):
        cases = {"red gate": {"gate_passes": False}, "no machine": {"machines": []},
                 "two machines": {"machines": "two"}, "no rollback digest": {"digest": None},
                 "no volume": {"volume": None}}
        for name, case in cases.items():
            with self.subTest(name):
                fly = FakeFlyCore(machines=2 if case.get("machines") == "two" else 1)
                fly.gate_passes = case.get("gate_passes", True)
                if case.get("machines") == []:
                    fly.machines = []
                for field in ("digest", "volume"):
                    if field in case:
                        fly.machines[0][field] = None
                deployer = self._fly_core_deployer(fly)
                before = json.loads(self.config.deployment_file.read_text())
                with self.assertRaisesRegex(DeployError, "gate exited|activation refused") as raised:
                    deployer.observe()
                self.assertFalse({"deploy", "machine", "build"} & set(fly.keys()))
                after = json.loads(self.config.deployment_file.read_text())
                self.assertEqual(after["fly_core"], before["fly_core"])
                self.assertEqual(after["deployed_commit"], "a" * 40)
                if name == "red gate":
                    self.assertEqual(fly.keys(), ["gate"])
                    self.assertEqual(after["failed_candidate"]["commit"], "b" * 40)
                self._assert_token_confined(fly, raised.exception)

    def test_fly_core_failed_readiness_restores_the_previous_image_on_the_same_volume(self):
        cases = {"restored": ({FakeFlyCore.BUILT}, {}),
                 "stale build": (set(), {}),
                 "deploy exit": (set(), {"deploy": 1}),
                 "rollback failed": ({FakeFlyCore.BUILT, FakeFlyCore.PREVIOUS}, {})}
        for name, (unready, failing) in cases.items():
            with self.subTest(name):
                fly = FakeFlyCore()
                fly.unready, fly.failing = set(unready), dict(failing)
                fly.stale = name == "stale build"
                deployer = self._fly_core_deployer(fly)
                before = self.config.deployment_file.read_bytes()
                with self.assertRaises(DeployError) as raised:
                    deployer.observe()
                message = str(raised.exception)
                self.assertEqual(self.config.deployment_file.read_bytes(), before)
                self.assertEqual(fly.machines[0]["id"], "e780")
                self.assertEqual(fly.restored["image"], f"registry.fly.io/agentos-core@{fly.PREVIOUS}")
                self.assertEqual(fly.restored["mounts"], [{"volume": "vol_core", "path": "/data"}])
                self.assertEqual(fly.restored["env"], {"A": "1"})
                (_, update, _), = [call for call in fly.calls if call[0] == "machine"]
                self.assertEqual(update[:4], ["fly", "machine", "update", "e780"])
                self.assertEqual(fly.machines[0]["digest"], fly.PREVIOUS)
                self.assertEqual(raised.exception.fly_core_rollback["status"],
                                 "failed" if name == "rollback failed" else "restored")
                if name == "rollback failed":
                    self.assertIn("rollback failed: fly-core readiness failed", message)
                else:
                    self.assertIn(f"rollback restored registry.fly.io/agentos-core@{fly.PREVIOUS}", message)
                    self.assertEqual(fly.keys()[-1], "machines")  # restored image confirmed
                self.assertFalse(raised.exception.deployment_timing["complete"])
                deployer.record_deploy_receipts.assert_not_called()
                self._assert_token_confined(fly, raised.exception)

    def test_fly_core_release_waits_for_a_delivery_but_not_planning_or_pipelines(self):
        # Planning turns and pipelines are re-attached or resumed after the
        # restart; a delivery's five-minute access grant would not survive it.
        fly = FakeFlyCore()
        deployer = self._fly_core_deployer(fly)
        deployer.active_planning_jobs = lambda: 2
        result = deployer.observe()
        self.assertEqual(result["status"], "deployed")
        self.assertNotIn("drain_overrun", result)

        fly = FakeFlyCore()
        deployer = self._fly_core_deployer(fly, deliveries=[["grant-1"]])
        before = self.config.deployment_file.read_bytes()
        result = deployer.observe()
        result.pop("deployment_timing")
        self.assertEqual(result, {"status": "deferred", "reason": "delivery_in_progress",
                                  "grants": ["grant-1"], "commit": "b" * 40})
        self.assertIn("build", fly.keys())
        self.assertNotIn("deploy", fly.keys())
        self.assertEqual([argv for key, argv, _ in fly.calls if key == "delivering"],
                         [[DELIVERY_INTENT_WINDOW_SECONDS]])
        self.assertEqual(self.config.deployment_file.read_bytes(), before)
        self.assertEqual(list((self.state / "deploy-candidates").iterdir()), [])
        deployer.port_owner.assert_not_called()

    def test_fly_core_release_validates_landing_narrowed_receipts(self):
        candidate = "b" * 40
        deployer, runs = self._landing_gated_deployer(candidate, covered=["test_alpha", "test_beta"])
        receipt = deployer.evaluate_candidate_gate(candidate)
        fly = FakeFlyCore()
        result = self._fly_core_cycle(deployer, fly, candidate).observe()
        self.assertEqual(len(runs), 1)
        self.assertNotIn("gate", fly.keys())  # the narrowed receipt was validated and reused
        self.assertEqual((result["status"], result["gate"]),
                         ("deployed", {**receipt["result"], "assurance": result["gate"]["assurance"]}))

        # A red deploy gate stands against full landing coverage: the whole
        # selection reruns before anything is released.
        candidate = "c" * 40
        deployer, runs = self._landing_gated_deployer(
            candidate, covered=[*self.LANDING_SELECTION, *SMOKE_CHECKS])
        evidence = self.state / "verification-evidence" / "deploy"
        (evidence / f"{candidate}.json").write_text(json.dumps({
            "schema": "agentos.deploy-gate-receipt.v1",
            "binding": {"head_commit": candidate, "tree": "tree"},
            "result": {"passed": False, "exit_code": 2, "failed_modules": ["test_alpha"]}}))
        fly = FakeFlyCore()
        result = self._fly_core_cycle(deployer, fly, candidate).observe()
        (_, gate, _), = [call for call in fly.calls if call[0] == "gate"]
        self.assertEqual(self._gate_modules(gate), self.LANDING_SELECTION)
        self.assertEqual(fly.keys().index("gate"), 0)
        self.assertEqual(result["status"], "deployed")

    def test_fly_core_deferral_never_heals_the_gate_hosts_serve(self):
        class Deferred(Deployer):
            started = 0
            def _observe(self, *, fly_core=False):
                return {"status": "deferred", "reason": "verifying_reviewing_active",
                        "commit": "new", "fly_core": fly_core}
            def validate_checkout(self): return "old"
            def port_owner(self): return None
            def start_service(self):
                self.started += 1
                return SimpleNamespace(pid=4343)
            def prove(self, process): pass

        for target, heals in (("fly-core", False), ("jammy", True), (None, True)):
            with self.subTest(target=target):
                self._target(target)
                deployer = Deferred(self.config)
                result = deployer.observe()
                self.assertEqual(result["fly_core"], not heals)
                self.assertEqual("serve_respawn" in result, heals)
                self.assertEqual(deployer.started, int(heals))

    def test_unset_and_explicit_jammy_targets_keep_the_jammy_cycle(self):
        from agentos import policy as policy_mod
        entry = policy_mod.REGISTRY["deploy.target"]
        self.assertEqual((entry.type, entry.default, entry.bounds),
                         ("enum", "jammy", frozenset({"jammy", "fly-core"})))
        self.enterContext(mock.patch.dict(sys.modules, {"psycopg": None}))
        original = self.config.deployment_file.read_bytes()
        observed = []
        for target in (None, "jammy", "not-a-target"):
            shutil.rmtree(self.state / "verification-evidence", ignore_errors=True)
            self.config.deployment_file.write_bytes(original)
            self._target(target)
            fly = FakeFlyCore()
            deployer = Deployer(self.config, run=fly, monotonic=FakeClock().monotonic)
            self._stub_candidate_worktree(deployer, "b" * 40)
            deployer.validate_checkout = lambda: "a" * 40
            deployer.fetch_candidate = lambda: "b" * 40
            deployer.active_planning_jobs = lambda: 0
            deployer.port_owner = lambda: 111
            deployer.service_environment = lambda: {}
            deployer.stop_owner = lambda pid: None
            deployer.start_service = lambda: Process()
            deployer.prove = lambda process: {"commit": "b" * 40}
            deployer.record_deploy_receipts = lambda *args: {}
            deployer.sync_remote_checkouts = lambda commit: []
            deployer._release_fly_core = mock.Mock(side_effect=AssertionError("no Fly release"))
            with mock.patch("agentos.deploy.await_verifying_reviewing_drain",
                            return_value={"drained": True, "mission_ids": []}), \
                    mock.patch("agentos.deploy.time.time", return_value=1_700_000_000.0):
                result = deployer.observe()
            self.assertEqual(deployer._deploy_target(), "jammy")
            observed.append(([call[:2] for call in fly.calls], result,
                             self.config.deployment_file.read_bytes()))
        self.assertEqual(observed[0], observed[1])
        self.assertEqual(observed[0], observed[2])
        calls, result, attestation = observed[0]
        self.assertEqual([key for key, _ in calls], ["gate"])
        self.assertEqual((result["status"], result["pid"]), ("deployed", 222))
        self.assertNotIn("target", result)
        self.assertEqual(json.loads(attestation)["deployed_commit"], "b" * 40)
        self.assertNotIn("fly_core", json.loads(attestation))

    def _portless_prover(self, port_owner, opener):
        """A proving deployer with an injected clock and port observation."""
        clock = FakeClock()
        deployer = Deployer(
            DeployConfig(self.repo, self.python, self.state),
            monotonic=clock.monotonic, sleep=clock.sleep,
            run=expectations_run(candidate_expectations()), opener=opener)
        deployer._output = mock.Mock(return_value="a" * 40)
        deployer.port_owner = port_owner
        deployer.terminate_portless_serve = mock.Mock()
        return deployer, clock

    def test_portless_serve_within_settling_window_is_not_killed(self):
        """An alive serve that has not bound yet is mid-startup, not dead:
        inside the settling window the proof keeps observing (the watchdog
        verdict stays unchanged) and nothing is killed."""
        expectations = candidate_expectations()
        readiness = ready_payload(
            "a" * 40, "a" * 40, expectations["policy_digest"],
            expectations["graph_schema_version"])
        process = Process()
        bind_at = PORTLESS_SETTLING_SECONDS - 30.0
        deployer, clock = self._portless_prover(
            lambda: process.pid if clock.now >= bind_at else None,
            lambda *a, **k: Response(json.dumps(readiness).encode()))
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            deployer.prove(process)
        self.assertGreaterEqual(clock.now, bind_at)
        deployer.terminate_portless_serve.assert_not_called()
        self.assertIn("verdict=unchanged", stdout.getvalue())

    def test_portless_serve_beyond_settling_window_is_killed(self):
        """The same alive pid still portless past the settling window will
        never bind: its process group is reaped and the refusal names the
        pid and the portless duration."""
        process = Process()
        deployer, clock = self._portless_prover(
            lambda: None, lambda *a, **k: Response(b"{}"))
        with redirect_stdout(io.StringIO()):
            with self.assertRaises(PortlessServeError) as caught:
                deployer.prove(process)
        deployer.terminate_portless_serve.assert_called_once_with(process)
        self.assertEqual(caught.exception.pid, process.pid)
        self.assertGreaterEqual(
            caught.exception.portless_seconds, PORTLESS_SETTLING_SECONDS)
        self.assertIn(str(process.pid), str(caught.exception))
        self.assertIn("failing to bind", str(caught.exception))

    def test_port_owning_serve_resets_settling_state(self):
        """A serve that owns the port resets the settling window: portless
        stretches that only SUM past the window never trigger a kill, and
        the proof still completes once readiness attests."""
        expectations = candidate_expectations()
        readiness = ready_payload(
            "a" * 40, "a" * 40, expectations["policy_digest"],
            expectations["graph_schema_version"])
        process = Process()
        window = PORTLESS_SETTLING_SECONDS

        def port_owner():
            if clock.now < window - 20:          # portless, under the window
                return None
            if clock.now < window:               # bound: resets the window
                return process.pid
            if clock.now < 2 * window - 20:      # portless again, under it
                return None
            return process.pid                   # bound and ready

        def opener(*_a, **_k):
            if clock.now < 2 * window - 20:
                raise ConnectionRefusedError("still starting up")
            return Response(json.dumps(readiness).encode())

        deployer, clock = self._portless_prover(port_owner, opener)
        with redirect_stdout(io.StringIO()):
            deployer.prove(process)
        self.assertGreaterEqual(clock.now, 2 * window - 20)
        deployer.terminate_portless_serve.assert_not_called()

    def test_unchanged_cycle_respawns_portless_serve_with_reason(self):
        """An unchanged cycle whose serve stays portless past the settling
        window is healed exactly like the dead-serve case: the kill (done in
        prove) earns one replacement spawn and the result keeps the existing
        "respawned" status with the kill recorded as its reason."""
        class Respawn(Deployer):
            def __init__(self, config):
                super().__init__(config)
                self.started = 0
                self.proofs = []
            def validate_checkout(self): return "old"
            def fetch_candidate(self): return "old"
            def discard_candidate_stage(self, candidate): pass
            def port_owner(self): return None
            def start_service(self):
                self.started += 1
                return SimpleNamespace(pid=4000 + self.started)
            def prove(self, process):
                self.proofs.append(process.pid)
                if len(self.proofs) == 1:
                    raise PortlessServeError(process.pid, 200.0)

        deployer = Respawn(self.config)
        result = deployer.observe()
        self.assertEqual(result["status"], "respawned")
        self.assertEqual(result["pid"], 4002)
        self.assertEqual((deployer.started, deployer.proofs), (2, [4001, 4002]))
        self.assertIn("4001", result["reason"])
        self.assertIn("200s", result["reason"])
        self.assertIn("failing to bind", result["reason"])

        # A replacement that is itself portless past the window fails closed
        # instead of kill/respawn looping forever.
        looping = Respawn(self.config)
        looping.prove = mock.Mock(
            side_effect=PortlessServeError(4242, 200.0))
        with self.assertRaisesRegex(DeployError, "serve respawn failed"):
            looping.observe()
        self.assertEqual(looping.started, 2)

    def test_service_spawn_uses_devnull_stdin(self):
        """serve must never inherit the launch context's stdin: a dying tty
        fd cascaded Errno 9 into every contained-verification python on
        2026-07-27."""
        spawns = {}

        def popen(argv, **kwargs):
            spawns.update(kwargs)
            return SimpleNamespace(pid=7)

        deployer = Deployer(self.config, popen=popen)
        with mock.patch.object(
                deployer, "service_environment", return_value={}), \
                mock.patch.object(deployer, "_output", return_value="x" * 40):
            deployer.start_service()
        self.assertEqual(spawns["stdin"], subprocess.DEVNULL)

    def test_port_owner_missing_lsof_is_explicit_error(self):
        deployer = Deployer(self.config)
        with mock.patch("agentos.deploy.shutil.which", return_value=None), \
                mock.patch.object(
                    deployer, "_run",
                    side_effect=FileNotFoundError(2, "lsof")), \
                self.assertRaisesRegex(DeployError, "lsof unavailable"):
            REAL_PORT_OWNER(deployer)

    def test_gate_image_is_built_remotely_where_docker_is_absent(self):
        """A host without Docker (the hosted core) builds the gate image with flyctl."""
        candidate = "ab" * 20
        app, repository = "agentos-stage1-probe", "registry.fly.io/agentos-stage1-probe"
        digest = "sha256:" + "cd" * 32
        token = "fly-token-fixture"
        self.config.fly_api_token_file.write_text(token)
        calls = []

        def run(argv, **kwargs):
            calls.append((argv, kwargs))
            if argv[0] == "flyctl":
                return subprocess.CompletedProcess(argv, 0, stdout=f"image: {repository}:gate-{candidate[:12]}@{digest}\n", stderr="")
            if "--verdict-path" in argv:
                self._write_green_gate_verdict(argv)
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

        deployer = Deployer(self.config, run=run, monotonic=FakeClock().monotonic,
                            registry_http=lambda url, headers: 200)
        self._stub_candidate_worktree(deployer, candidate, events=[])
        which = {"docker": None, "flyctl": "/usr/local/bin/flyctl"}
        with mock.patch.dict(os.environ, {FLY_GATE_IMAGE_VAR: repository, FLY_GATE_APP_VAR: app,
                                          FLY_GATE_REGION_VAR: "lax"}), \
                mock.patch("agentos.deploy.shutil.which", side_effect=lambda name: which.get(name)):
            deployer.evaluate_candidate_gate(candidate, full_suite=True)
        self.assertFalse(any(argv[0] == "docker" for argv, _ in calls))
        build = next(call for call in calls if call[0][0] == "flyctl")
        self.assertEqual(build[0], [
            "flyctl", "deploy", "--app", app, "--config", "fly.gate.toml", "--build-only", "--push", "--yes",
            "--image-label", f"gate-{candidate[:12]}",
            "--build-arg", f"CANDIDATE_COMMIT={candidate}"])
        self.assertEqual(tomllib.loads((ROOT / "fly.gate.toml").read_text())["build"]["dockerfile"],
                         "tools/fly-gate/Dockerfile")
        self.assertEqual(build[1]["env"]["FLY_API_TOKEN"], token)
        self.assertEqual(build[1]["env"]["HOME"], str(self.state / "fly-home"))
        self.assertTrue((self.state / "fly-home").is_dir())
        self.assertIn("diagnostics-candidates", build[1]["cwd"])
        gate = next(call for call in calls if "--verdict-path" in call[0])
        self.assertIn(f"{repository}@{digest}", gate[0])
        self.assertNotIn("--fly-allow-local-fallback", gate[0])

    def test_low_disk_defers_before_gating_and_binds_no_failure(self):
        import collections
        usage = collections.namedtuple("usage", "total used free")
        class LowDisk(Deployer):
            gates = 0
            def validate_checkout(self): return "old"
            def fetch_candidate(self): return "new"
            def active_planning_jobs(self): return 0
            def gate_candidate(self, candidate): self.gates += 1
        deployer = LowDisk(self.config)
        with mock.patch("agentos.deploy.policy_mod.fast_path_enabled", return_value=False), \
                mock.patch("agentos.deploy.shutil.disk_usage",
                           return_value=usage(100, 99, 2 * 1024 ** 3)):
            result = deployer.observe()
        self.assertEqual(result["reason"], "disk_space_below_floor")
        self.assertEqual(result["status"], "deferred")
        self.assertEqual(result["free_bytes"], 2 * 1024 ** 3)
        self.assertEqual(deployer.gates, 0)
        self.assertIsNone(deployer._candidate_failure("new"))

    def test_overloaded_host_defers_gate_and_flake_rerun_until_bounded(self):
        """Idea 01M2K2GQRM: an overloaded host defers the gate and the
        once-ever flake re-gate, records the sampled load, re-observes each
        cycle, and gates anyway once the deferral bound has passed."""
        from agentos import deploy as deploy_mod

        class Loaded(Deployer):
            planning = 1
            def validate_checkout(self): return "old"
            def fetch_candidate(self): return "new"
            def active_planning_jobs(self): return self.planning
            def planning_job_detail(self): return []
            def _changed_paths(self, previous, candidate): return []
            def gate_candidate(self, candidate):
                raise AssertionError("must not gate")

        deployer = Loaded(self.config)
        attestation = lambda: json.loads(self.config.deployment_file.read_text())
        with mock.patch("agentos.deploy.os.getloadavg", return_value=(30.0, 20.0, 10.0)), \
                mock.patch("agentos.deploy.os.cpu_count", return_value=10):
            first = deployer.observe()
            second = deployer.observe()
        self.assertEqual(first["status"], "deferred")
        self.assertEqual(first["reason"], "host_load_above_ceiling")
        self.assertEqual((first["load_1m"], first["ceiling"], first["cpu_count"]), (30.0, 15.0, 10))
        self.assertEqual((first["samples"], second["samples"]), (1, 2))
        self.assertEqual(second["deferred_since"], first["deferred_since"])
        self.assertEqual(attestation()["host_load_deferral"]["samples"], 2)
        self.assertIsNone(deployer._candidate_failure("new"))

        with mock.patch("agentos.deploy.os.getloadavg", return_value=(3.0, 4.0, 5.0)), \
                mock.patch("agentos.deploy.os.cpu_count", return_value=10):
            recovered = deployer.observe()
        self.assertEqual(recovered["reason"], "planning_jobs_active")
        self.assertNotIn("host_load_deferral", attestation())

        state = attestation()
        state["host_load_deferral"] = {
            "commit": "new", "first_at": time.time() - deploy_mod.HOST_LOAD_DEFER_MAX_SECONDS - 1,
            "samples": 9}
        self.config.deployment_file.write_text(json.dumps(state))
        with mock.patch("agentos.deploy.os.getloadavg", return_value=(30.0, 20.0, 10.0)), \
                mock.patch("agentos.deploy.os.cpu_count", return_value=10):
            bounded = deployer.observe()
        self.assertEqual(bounded["reason"], "planning_jobs_active")
        self.assertEqual(attestation()["host_load_deferral"]["samples"], 10)

        # A pure-wedge red keeps its one re-gate while the host is overloaded.
        state = attestation()
        state.pop("host_load_deferral", None)
        state["failed_candidate"] = {
            "commit": "new", "detail": "d", "failed_at": 1.0,
            "failed_modules": ["test_z"], "wedged_modules": ["test_z"]}
        self.config.deployment_file.write_text(json.dumps(state))
        with mock.patch("agentos.deploy.os.getloadavg", return_value=(30.0, 20.0, 10.0)), \
                mock.patch("agentos.deploy.os.cpu_count", return_value=10):
            deferred = deployer.observe()
        self.assertEqual(deferred["reason"], "host_load_above_ceiling")
        self.assertNotIn("flake_rerun", attestation()["failed_candidate"])
        with mock.patch("agentos.deploy.os.getloadavg", return_value=(3.0, 4.0, 5.0)), \
                mock.patch("agentos.deploy.os.cpu_count", return_value=10):
            spent = deployer.observe()
        self.assertEqual(spent["reason"], "planning_jobs_active")
        self.assertNotIn("flake_rerun", attestation()["failed_candidate"])

    def test_work_starting_during_gate_defers_before_restart(self):
        class Racing(Deployer):
            planning = iter([0, 1])
            gates = 0
            def validate_checkout(self): return "old"
            def fetch_candidate(self): return "new"
            def active_planning_jobs(self): return next(self.planning)
            def gate_candidate(self, candidate): self.gates += 1
            def stop_owner(self, pid): self.fail = True
        deployer = Racing(self.config)
        with mock.patch(
                "agentos.deploy.policy_mod.fast_path_enabled",
                return_value=False):
            result = deployer.observe()
        self.assertEqual(result["reason"], "planning_jobs_active")
        self.assertEqual(deployer.gates, 1)
        self.assertFalse(hasattr(deployer, "fail"))

    def test_heartbeat_verifying_reviewing_field_roundtrips(self):
        """The heartbeat's verifying_reviewing field survives a
        write_heartbeat/read_heartbeat round trip unchanged, and defaults to
        empty when the caller does not pass any."""
        from agentos.worker import read_heartbeat, write_heartbeat
        write_heartbeat(
            self.state, canaries_ready=True,
            verifying_reviewing=["m1", "m2"], now=1000.0)
        beat = read_heartbeat(self.state, now=1000.0 + 5)
        self.assertEqual(beat["verifying_reviewing"], ["m1", "m2"])
        self.assertEqual(beat["worker_started_at"], 1000.0)

        write_heartbeat(
            self.state, canaries_ready=True, now=2000.0,
            worker_started_at=1500.0)
        beat = read_heartbeat(self.state, now=2000.0 + 5)
        self.assertEqual(beat["verifying_reviewing"], [])
        self.assertEqual(beat["worker_started_at"], 1500.0)

    def test_restart_never_stops_the_owner_while_verifying_reviewing_active(self):
        """The restart sequence must observe the drain before every
        stop_owner() call: while a fabricated heartbeat still reports
        in-flight VERIFYING/REVIEWING missions, the cycle defers and never
        touches the live serve process."""
        from agentos.worker import write_heartbeat
        write_heartbeat(
            self.state, canaries_ready=True,
            verifying_reviewing=["m-reviewing"], now=time.time())

        class WouldKill(Deployer):
            validations = iter(["old", "old"])
            def validate_checkout(self): return next(self.validations)
            def fetch_candidate(self): return "new"
            def gate_candidate(self, candidate): pass
            def active_planning_jobs(self): return 0
            def stop_owner(self, pid):
                raise AssertionError(
                    "stop_owner must not run while V/R missions are live")

        deployer = WouldKill(
            self.config, sleep=lambda _: None)
        with mock.patch(
                "agentos.deploy.VERIFYING_REVIEWING_DRAIN_TIMEOUT_SECONDS",
                -1.0):
            result = deployer.observe()
        self.assertEqual(result["status"], "deferred")
        self.assertEqual(result["reason"], "verifying_reviewing_active")
        self.assertEqual(result["mission_ids"], ["m-reviewing"])

    def test_deleted_mission_defer_symbols_are_gone(self):
        source = (ROOT / "agentos/deploy.py").read_text()
        for token in (
            "ACTIVE_MISSION_DEFER_SECONDS", "missions_executing",
            "active_executing_missions", "_mission_defer_expired",
            "clear_mission_defer",
        ):
            self.assertNotIn(token, source)

    def test_restart_environment_is_canonical(self):
        self.config.token_file.write_text("secret\n")
        deployer = Deployer(self.config)
        deployer._output = mock.Mock(return_value="a" * 40)
        installed = Path("/fixture/installed/grok")
        with mock.patch.dict(os.environ, {}, clear=True), mock.patch(
                "agentos.deploy.GrokAdapter.resolve_executable", return_value=installed):
            env = deployer.service_environment()
        self.assertEqual(env["AGENTOS_TS_IDENTITY"], TS_IDENTITY)
        self.assertEqual(env["AGENTOS_AGENT_TOKEN"], "secret")
        self.assertEqual(env["AGENTOS_GROK_BIN"], str(installed))
        self.assertEqual(env["AGENTOS_STATE_ROOT"], str(self.state))
        self.assertEqual(env["AGENTOS_BUILD_COMMIT"], "a" * 40)
        self.assertNotIn("AGENTOS_POLICY_DIGEST", env)
        self.assertEqual(env["PYTHONDONTWRITEBYTECODE"], "1")

    def test_service_never_imports_or_writes_checkout_bytecode(self):
        self.config.token_file.write_text("secret\n")
        calls = []
        deployer = Deployer(
            self.config,
            popen=lambda command, **kwargs: (
                calls.append((command, kwargs)) or Process()))
        deployer._output = mock.Mock(return_value="a" * 40)
        deployer.start_service()
        command, kwargs = calls[0]
        self.assertEqual(
            command,
            [str(self.python), "-B", "-m", "agentos", "serve"])
        self.assertEqual(kwargs["env"]["PYTHONDONTWRITEBYTECODE"], "1")

    def test_proof_requires_new_pid_and_exact_readiness(self):
        from agentos.graph import SCHEMA_VERSION
        from agentos.server import policy_identity

        process = Process()
        proof_config = DeployConfig(self.repo, self.python, self.state)
        clock = iter([0, 0, 2])
        digest = policy_identity(self.state)["digest"]
        observed_at = time.time()
        payload = {
            "status": "ready",
            "build": {
                "commit": "a" * 40, "tree": "a" * 40, "exact": True,
                "expected_match": True,
            },
            "policy": {
                "status": "ready", "digest": digest,
            },
            "state": {
                "status": "ready", "compatible": True,
                "schema_version": SCHEMA_VERSION,
                "expected_schema_version": SCHEMA_VERSION,
            },
            "critical_dependencies": {
                "graph": "ready", "policy": "ready",
                "startup_canaries": "complete",
                "engine_canaries": "degraded",
            },
            "healthy_execution_engines": 1,
            "engine_canaries": [
                {
                    "engine": "codex", "state": "healthy", "passed": True,
                    "observed_at": observed_at, "latency_ms": 1,
                },
                {
                    "engine": "claude", "state": "unhealthy", "passed": False,
                    "observed_at": observed_at, "latency_ms": 1,
                    "failure_kind": "nonzero_exit",
                    "error": "authentication failed",
                },
            ],
            "latency_slo": "met",
            "elapsed_ms": 1,
        }
        deployer = Deployer(proof_config, monotonic=lambda: next(clock),
                            sleep=lambda _: None,
                            run=expectations_run(
                                candidate_expectations(policy_digest=digest)),
                            opener=lambda *a, **k: Response(json.dumps(payload).encode()))
        deployer._output = mock.Mock(return_value="a" * 40)
        deployer.port_owner = lambda: 111
        stopped = ExitingProcess()
        deployer.port_owner = lambda: 111
        with self.assertRaisesRegex(DeployError, "new service exited with 17"):
            deployer.prove(stopped)
        deployer = Deployer(proof_config,
                            run=expectations_run(
                                candidate_expectations(policy_digest=digest)),
                            opener=lambda *a, **k: Response(json.dumps(payload).encode()))
        deployer._output = mock.Mock(return_value="a" * 40)
        deployer.port_owner = lambda: process.pid
        deployer.prove(process)

        contradictory = {
            **payload,
            "build": {**payload["build"], "exact": False},
            "policy": {
                "status": "unavailable", "digest": digest,
            },
            "state": {
                **payload["state"], "status": "unavailable",
                "schema_version": SCHEMA_VERSION + 1,
            },
            "critical_dependencies": {
                **payload["critical_dependencies"],
                "graph": "unavailable",
                "engine_canaries": "degraded",
            },
        }
        clock = iter([0, 0, 2])
        rejected = Deployer(
            proof_config, monotonic=lambda: next(clock), sleep=lambda _: None,
            run=expectations_run(
                candidate_expectations(policy_digest=digest)),
            opener=lambda *a, **k: Response(
                json.dumps(contradictory).encode(),
            ),
        )
        rejected._output = mock.Mock(return_value="a" * 40)
        rejected.port_owner = lambda: process.pid
        with self.assertRaisesRegex(DeployError, "new service exited with 17"):
            rejected.prove(ExitingProcess())

        for invalid_capacity in (
            {},
            {"healthy_execution_engines": 0, "engine_canaries": payload["engine_canaries"]},
            {"healthy_execution_engines": 1, "engine_canaries": [{"engine": "codex"}]},
            {"healthy_execution_engines": 1, "engine_canaries": [{
                **payload["engine_canaries"][0], "readiness_source": "fly_host_registry",
                "availability_state": "available", "availability_observed_at": observed_at,
            }]},
            {"healthy_execution_engines": 1, "engine_canaries": [{
                **payload["engine_canaries"][0], "readiness_source": "fly_host_registry",
                "availability_state": "available", "availability_observed_at": observed_at,
                "observed_at": None, "latency_ms": None,
            }]},
            {
                "healthy_execution_engines": 1,
                "engine_canaries": [{
                    **payload["engine_canaries"][0],
                    "observed_at": observed_at - 25 * 60 * 60,
                }],
            },
        ):
            candidate = {**payload, **invalid_capacity}
            if not invalid_capacity:
                candidate.pop("healthy_execution_engines")
                candidate.pop("engine_canaries")
            clock = iter([0, 0, 2])
            rejected = Deployer(
                proof_config, monotonic=lambda: next(clock),
                sleep=lambda _: None,
                run=expectations_run(
                    candidate_expectations(policy_digest=digest)),
                opener=lambda *a, body=json.dumps(candidate).encode(), **k:
                    Response(body),
            )
            rejected._output = mock.Mock(return_value="a" * 40)
            rejected.port_owner = lambda: process.pid
            with self.assertRaisesRegex(DeployError, "new service exited with 17"):
                rejected.prove(ExitingProcess())

    def test_elapsed_time_never_fails_a_cold_start(self):
        """Missing-port and unavailable-readiness observations continue well
        past the legacy deadline and can still become a successful proof."""
        expectations = candidate_expectations()
        readiness = ready_payload(
            "a" * 40, "a" * 40, expectations["policy_digest"],
            expectations["graph_schema_version"],
        )
        for condition in ("missing_port", "unavailable_readiness"):
            with self.subTest(condition=condition):
                clock = FakeClock()
                process = Process()

                def port_owner():
                    if condition == "missing_port" and clock.now < 2.0:
                        return None
                    return process.pid

                def opener(*_a, **_k):
                    if condition == "unavailable_readiness" and clock.now < 2.0:
                        raise ConnectionRefusedError("still starting up")
                    return Response(json.dumps(readiness).encode())

                deployer = Deployer(
                    DeployConfig(self.repo, self.python, self.state),
                    monotonic=clock.monotonic, sleep=clock.sleep,
                    run=expectations_run(expectations), opener=opener,
                )
                deployer._output = mock.Mock(return_value="a" * 40)
                deployer.port_owner = port_owner
                deployer.prove(process)
                self.assertGreaterEqual(clock.now, 2.0)
                self.assertGreater(clock.sleeps, 0)

    def _proving_deployer(self, expectations, readiness, **kwargs):
        calls = kwargs.pop("calls", None)
        config = DeployConfig(self.repo, self.python, self.state)
        deployer = Deployer(
            config,
            run=expectations_run(expectations, calls=calls),
            opener=lambda *a, **k: Response(json.dumps(readiness).encode()),
            **kwargs)
        deployer._output = mock.Mock(return_value="a" * 40)
        deployer.port_owner = lambda: Process.pid
        return deployer

    def test_candidate_policy_digest_governs_the_health_proof(self):
        """A candidate that changes the policy registry (as #262's
        deploy.gate_timeout_seconds did) attests a digest the DRIVER's own
        in-process policy_identity cannot produce. The proof must follow the
        candidate-computed digest: readiness attesting it proves, readiness
        attesting the driver's own digest is refused."""
        from agentos.server import policy_identity
        driver_digest = policy_identity(self.state)["digest"]
        candidate_digest = "sha256:" + "c" * 64
        self.assertNotEqual(candidate_digest, driver_digest)
        expectations = candidate_expectations(policy_digest=candidate_digest)

        ready = ready_payload("a" * 40, "a" * 40, candidate_digest,
                              expectations["graph_schema_version"])
        self._proving_deployer(expectations, ready).prove(Process())

        attesting_driver = ready_payload(
            "a" * 40, "a" * 40, driver_digest,
            expectations["graph_schema_version"])
        clock = FakeClock()
        rejected = self._proving_deployer(
            expectations, attesting_driver,
            monotonic=clock.monotonic, sleep=clock.sleep)
        with self.assertRaisesRegex(DeployError, "new service exited with 17"):
            rejected.prove(ExitingProcess())
        self.assertEqual(
            json.loads(self.config.deployment_file.read_text())
            ["deployed_commit"], "a" * 40)

    def test_candidate_graph_schema_version_governs_the_health_proof(self):
        """A candidate that bumps the graph schema version proves only when
        readiness attests the CANDIDATE's version, never the driver's."""
        from agentos.graph import SCHEMA_VERSION
        candidate_version = SCHEMA_VERSION + 100
        expectations = candidate_expectations(
            graph_schema_version=candidate_version)

        ready = ready_payload("a" * 40, "a" * 40,
                              expectations["policy_digest"],
                              candidate_version)
        self._proving_deployer(expectations, ready).prove(Process())

        attesting_driver = ready_payload("a" * 40, "a" * 40,
                                         expectations["policy_digest"],
                                         SCHEMA_VERSION)
        clock = FakeClock()
        rejected = self._proving_deployer(
            expectations, attesting_driver,
            monotonic=clock.monotonic, sleep=clock.sleep)
        with self.assertRaisesRegex(DeployError, "new service exited with 17"):
            rejected.prove(ExitingProcess())

    def test_expectation_acquisition_failures_fail_closed_without_recording(self):
        """Every expectation-subprocess failure mode raises DeployError so
        the deploy takes the rollback-and-do-not-record path."""
        expectations = candidate_expectations()

        def completed(returncode=0, stdout="", stderr=""):
            def run(argv, **kwargs):
                return subprocess.CompletedProcess(argv, returncode, stdout,
                                                   stderr)
            return run

        def os_error(argv, **kwargs):
            raise OSError("exec failed")

        def payload_run(**changes):
            data = {**expectations, **changes}
            return completed(stdout=json.dumps(data))

        def missing_field_run():
            data = {k: v for k, v in expectations.items()
                    if k != "policy_digest"}
            return completed(stdout=json.dumps(data))

        cases = (
            ("candidate expectations exited 3",
             completed(returncode=3, stderr="boom")),
            ("could not be executed", os_error),
            ("not valid JSON", completed(stdout="")),
            ("not valid JSON", completed(stdout="not json\n")),
            ("schema is unsupported", payload_run(schema="other.v9")),
            ("policy_digest is missing or invalid", missing_field_run()),
            ("graph_schema_version is missing or invalid",
             payload_run(graph_schema_version="2")),
            ("canary_max_age_seconds is missing or invalid",
             payload_run(canary_max_age_seconds=-1)),
        )
        readiness = ready_payload("a" * 40, "a" * 40,
                                  expectations["policy_digest"],
                                  expectations["graph_schema_version"])
        for pattern, fake_run in cases:
            with self.subTest(pattern=pattern):
                deployer = Deployer(
                    DeployConfig(self.repo, self.python, self.state),
                    run=fake_run,
                    opener=lambda *a, **k: Response(
                        json.dumps(readiness).encode()))
                deployer._output = mock.Mock(return_value="a" * 40)
                deployer.port_owner = lambda: Process.pid
                with self.assertRaisesRegex(DeployError, pattern):
                    deployer.prove(Process())
                self.assertEqual(
                    json.loads(self.config.deployment_file.read_text())
                    ["deployed_commit"], "a" * 40)

    def test_expectations_subprocess_invocation_contract(self):
        """The entrypoint runs once per prove() call — never per poll — with
        the configured Python and -B, cwd at the deploy checkout, an explicit
        state root, AGENTOS_* stripped from its environment,
        PYTHONDONTWRITEBYTECODE=1, with no elapsed-time deadline."""
        clock = FakeClock()
        calls = []
        expectations = candidate_expectations()
        readiness = ready_payload("a" * 40, "a" * 40,
                                  expectations["policy_digest"],
                                  expectations["graph_schema_version"])
        attempts = {"n": 0}

        def opener(*a, **k):
            attempts["n"] += 1
            if attempts["n"] == 1:
                raise ConnectionRefusedError("still starting")
            return Response(json.dumps(readiness).encode())

        config = DeployConfig(self.repo, self.python, self.state)
        deployer = Deployer(
            config, run=expectations_run(expectations, calls=calls),
            opener=opener, monotonic=clock.monotonic, sleep=clock.sleep)
        deployer._output = mock.Mock(return_value="a" * 40)
        deployer.port_owner = lambda: Process.pid
        with mock.patch.dict(os.environ, {"AGENTOS_SECRET_LEAK": "1"}):
            deployer.prove(Process())
        self.assertGreater(attempts["n"], 1)  # a retry happened...
        self.assertEqual(len(calls), 1)       # ...without re-running expectations
        argv, kwargs = calls[0]
        self.assertEqual(argv, [
            str(self.python), "-B", "-m", "agentos.deploy_expectations",
            "--state-root", str(self.state),
        ])
        self.assertEqual(kwargs["cwd"], str(self.repo))
        self.assertEqual(kwargs["env"]["PYTHONDONTWRITEBYTECODE"], "1")
        self.assertFalse(any(
            name.startswith("AGENTOS_") for name in kwargs["env"]))
        self.assertNotIn("timeout", kwargs)
        # A second proof (e.g. the rollback proof) re-derives expectations
        # from whatever commit the checkout holds at that moment.
        deployer.prove(Process())
        self.assertEqual(len(calls), 2)

    def test_expectations_watchdog_reports_without_ending_the_effort(self):
        from agentos import deploy as deploy_module
        expectations = candidate_expectations()
        readiness = ready_payload(
            "a" * 40, "a" * 40, expectations["policy_digest"],
            expectations["graph_schema_version"],
        )

        def delayed_run(argv, **kwargs):
            time.sleep(0.02)
            return subprocess.CompletedProcess(
                argv, 0, json.dumps(expectations), "")

        deployer = Deployer(
            DeployConfig(self.repo, self.python, self.state),
            run=delayed_run,
            opener=lambda *a, **k: Response(json.dumps(readiness).encode()),
        )
        deployer._output = mock.Mock(return_value="a" * 40)
        deployer.port_owner = lambda: Process.pid
        with mock.patch.object(
                deploy_module, "HEALTH_WATCHDOG_REPORT_SECONDS", 0.005), \
                mock.patch("builtins.print") as report:
            deployer.prove(Process())
        report.assert_any_call(
            "deploy watchdog: candidate_expectations_alive=true "
            "verdict=unchanged",
            flush=True,
        )

    def test_candidate_required_readiness_only_adds_requirements(self):
        """required_readiness assertions extend the driver-owned floor; a
        candidate can demand MORE of readiness, never less."""
        expectations = candidate_expectations(required_readiness=[
            ["critical_dependencies.graph", "ready"],
            ["extensions.candidate_feature", "on"],
        ])
        base = ready_payload("a" * 40, "a" * 40,
                             expectations["policy_digest"],
                             expectations["graph_schema_version"])
        clock = FakeClock()
        rejected = self._proving_deployer(
            expectations, base, monotonic=clock.monotonic, sleep=clock.sleep)
        with self.assertRaisesRegex(DeployError, "new service exited with 17"):
            rejected.prove(ExitingProcess())
        extended = {**base, "extensions": {"candidate_feature": "on"}}
        self._proving_deployer(expectations, extended).prove(Process())

    def test_failed_candidate_expectations_roll_back_without_recording(self):
        """An expectation-acquisition failure on the candidate takes the
        rollback path, and the rollback proof derives its expectations from
        the RESTORED checkout (a second entrypoint invocation)."""
        from agentos.graph import SCHEMA_VERSION
        expectations = candidate_expectations()
        calls = []

        def flaky_run(argv, **kwargs):
            calls.append(argv)
            if len(calls) == 1:
                return subprocess.CompletedProcess(
                    argv, 1, "", "candidate boom")
            return subprocess.CompletedProcess(
                argv, 0, json.dumps(expectations), "")

        readiness = ready_payload("old", "tree",
                                  expectations["policy_digest"],
                                  SCHEMA_VERSION)

        class Flaky(Deployer):
            validations = iter(["old", "old"])
            head = "old"
            def validate_checkout(self): return next(self.validations)
            def fetch_candidate(self): return "new"
            def gate_candidate(self, candidate): pass
            def active_planning_jobs(self): return 0
            def service_environment(self): return {}
            def stop_owner(self, pid): pass
            def start_service(self): return Process()
            def _output(self, *args, **kwargs):
                if args == ("rev-parse", "HEAD"):
                    return self.head
                if args[0] == "show":
                    return "tree"
                if args[0] == "status":
                    return ""
                return super()._output(*args, **kwargs)
            def git(self, *args, **kwargs):
                if args[:2] == ("reset", "--hard"):
                    self.head = args[2]
                return subprocess.CompletedProcess([], 0, "", "")

        owners = iter([111, 111, Process.pid])
        deployer = Flaky(
            self.config, run=flaky_run,
            opener=lambda *a, **k: Response(json.dumps(readiness).encode()))
        deployer.port_owner = lambda: next(owners)
        with self.assertRaisesRegex(DeployError, "rollback restored old"):
            deployer.observe()
        self.assertEqual(deployer.head, "old")
        self.assertEqual(len(calls), 2)  # candidate proof + rollback proof
        self.assertEqual(
            json.loads(self.config.deployment_file.read_text())
            ["deployed_commit"], "a" * 40)

    def test_real_entrypoint_matches_in_process_policy_identity(self):
        """The shipped entrypoint, run against THIS repository checkout,
        reports the same digest the server computes in-process for the same
        state root, exits 0, and leaves no bytecode behind."""
        from agentos import deploy as deploy_module
        from agentos import deploy_expectations
        from agentos.engine_health import CANARY_MAX_AGE_SECONDS
        from agentos.graph import SCHEMA_VERSION
        from agentos.server import policy_identity

        def bytecode_artifacts():
            return {
                str(path) for path in ROOT.rglob("*")
                if path.name == "__pycache__" or path.suffix == ".pyc"
            }

        before = bytecode_artifacts()
        result = subprocess.run(
            [sys.executable, "-B", "-m", "agentos.deploy_expectations",
             "--state-root", str(self.state)],
            cwd=ROOT, text=True, capture_output=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(result.stdout)  # exactly one JSON object
        self.assertEqual(data["schema"], deploy_module.EXPECTATIONS_SCHEMA)
        self.assertEqual(data["schema"], deploy_expectations.SCHEMA)
        self.assertEqual(
            data["policy_digest"], policy_identity(self.state)["digest"])
        self.assertEqual(data["graph_schema_version"], SCHEMA_VERSION)
        self.assertEqual(
            data["canary_max_age_seconds"], CANARY_MAX_AGE_SECONDS)
        self.assertEqual(bytecode_artifacts(), before)

    def test_deprecated_timeout_policy_keys_are_retired(self):
        # deploy.health_timeout_seconds and deploy.gate_timeout_seconds were
        # pinned-to-zero compatibility values; #420 deleted both the policy
        # keys and the DeployConfig fields they fed, since startup/candidate
        # proof has no elapsed-time verdict (the watchdog reports
        # observations instead). Confirms the retirement holds from this
        # module's vantage point too (full key-registry coverage lives in
        # tests/test_policy.py::test_deprecated_pinned_timeout_keys_are_retired).
        from agentos import policy as policy_module
        store = policy_module.PolicyStore(
            policy_module.policy_path(self.state))
        for key in ("deploy.health_timeout_seconds",
                   "deploy.gate_timeout_seconds"):
            with self.subTest(key=key):
                self.assertNotIn(key, policy_module.registry())
                with self.assertRaises(policy_module.PolicyError):
                    store.get_float(key)
                with self.assertRaises(policy_module.PolicyError):
                    store.set_value(key, 5.0, "owner")
        self.assertFalse(hasattr(self.config, "health_timeout"))
        self.assertFalse(hasattr(self.config, "gate_timeout"))

    def test_driver_config_passes_through_deploy_once_unchanged(self):
        from agentos import deploy as deploy_module

        captured = {}

        class Capturing:
            def __init__(self, config):
                captured["config"] = config

            def observe(self):
                return {"status": "captured"}

        with mock.patch.object(deploy_module, "Deployer", Capturing):
            deploy_once(self.config)
        self.assertIs(captured["config"], self.config)
        self.assertEqual(captured["config"].state_root, self.state)

    def test_deploy_once_reuses_tree_index_proof_for_another_commit(self):
        candidate, previous, tree = "b" * 40, "a" * 40, "c" * 40
        receipt = {"schema": "agentos.deploy-gate-receipt.v1",
            "binding": {"head_commit": "d" * 40, "tree": tree, "environment": "test-environment",
                        "command": [str(self.python), "-B", *GATE]},
            "result": {"passed": True, "exit_code": 0,
                       "gate_scope": {"kind": "focused", "base_commit": previous, "modules": []}}}
        evidence = self.state / "verification-evidence" / "deploy"
        evidence.mkdir(parents=True)
        path = evidence / f"tree-{tree}.json"
        path.write_text(json.dumps(receipt))
        activated = []
        def git(_self, *args, **kwargs):
            self.assertEqual(args, ("reset", "--hard", candidate))
            activated.append(candidate)
        def output(_self, *args, **kwargs):
            return tree if args[0] == "show" else candidate if activated else previous
        # Keep the real cached receipt lookup and real candidate-binding guard.
        with mock.patch.object(Deployer, "validate_checkout", return_value=previous), \
                mock.patch.object(Deployer, "fetch_candidate", return_value=candidate), \
                mock.patch.object(Deployer, "_candidate_failure", return_value=None), \
                mock.patch.object(Deployer, "active_planning_jobs", return_value=0), \
                mock.patch.object(Deployer, "git", git), \
                mock.patch.object(Deployer, "_output", output), \
                mock.patch.object(Deployer, "port_owner", return_value=111), \
                mock.patch.object(Deployer, "service_environment", return_value={}), \
                mock.patch.object(Deployer, "stop_owner"), \
                mock.patch.object(Deployer, "start_service", return_value=Process()), \
                mock.patch.object(Deployer, "prove", return_value={"commit": candidate}), \
                mock.patch.object(Deployer, "record") as record, \
                mock.patch.object(Deployer, "discard_candidate_stage"), \
                mock.patch.object(Deployer, "record_deploy_receipts", return_value={}), \
                mock.patch.object(Deployer, "sync_remote_checkouts", return_value=[]), \
                mock.patch.object(Deployer, "sweep_stale_candidates", return_value=[]), \
                mock.patch("agentos.deploy.await_verifying_reviewing_drain", return_value={"drained": True}):
            result = deploy_once(self.config)
        self.assertEqual(result["status"], "deployed")
        self.assertEqual(result["commit"], candidate)
        self.assertEqual(result["gate"], {**receipt["result"], "assurance": result["gate"]["assurance"]})
        self.assertEqual(result["deployment_timing"]["gate_execution"], "historical_receipt")
        record.assert_called_once_with(candidate)
        self.assertEqual(json.loads(path.read_text()), receipt)

    def test_gate_subprocess_has_no_wall_clock_deadline(self):
        deployer = Deployer(self.config)
        seen = {}
        candidate = "f" * 40

        def fake_run(argv, **kwargs):
            seen.update(kwargs)
            return subprocess.CompletedProcess(argv, 1)

        with mock.patch.object(deployer, "git"), \
                mock.patch.object(deployer, "_output",
                                  side_effect=[
                                      candidate, "t" * 40, "",
                                      candidate,
                                      candidate, "t" * 40, "",
                                  ]), \
                mock.patch.object(deployer, "_run", side_effect=fake_run), \
                self.assertRaises(DeployError) as caught:
            deployer.gate_candidate(candidate)
        self.assertNotIn("timeout", seen)
        self.assertIn("exited 1", str(caught.exception))

    def test_record_only_after_proof(self):
        deployer = Deployer(self.config)
        commit = "b" * 40
        state = json.loads(self.config.deployment_file.read_text())
        state["failed_candidate"] = {
            "commit": "f" * 40, "detail": "red", "failed_at": 1.0,
        }
        self.config.deployment_file.write_text(json.dumps(state))
        with mock.patch.object(
                deployer, "_output",
                side_effect=lambda *args, **kwargs: (
                    commit if args == ("rev-parse", "HEAD") else "")):
            deployer.record(commit)
        state = json.loads(self.config.deployment_file.read_text())
        self.assertEqual(state["deployed_commit"], commit)
        self.assertEqual(state["checkout"], str(self.repo))
        self.assertNotIn("failed_candidate", state)

    def test_failed_proof_rolls_back_and_does_not_record(self):
        class Failed(Deployer):
            validations = iter(["old", "old"])
            head = "old"
            proofs = 0
            def validate_checkout(self): return next(self.validations)
            def fetch_candidate(self): return "new"
            def gate_candidate(self, candidate): pass
            def active_planning_jobs(self): return 0
            def port_owner(self): return 111
            def service_environment(self): return {}
            def stop_owner(self, pid): pass
            def start_service(self): return Process()
            def prove(self, process):
                self.proofs += 1
                if self.proofs == 1:
                    raise DeployError("bad doctor")
            def _output(self, *args, **kwargs):
                if args == ("rev-parse", "HEAD"):
                    return self.head
                if args[0] == "status":
                    return ""
                return super()._output(*args, **kwargs)
            def git(self, *args, **kwargs):
                self.commands = getattr(self, "commands", []) + [args]
                if args[:2] == ("reset", "--hard"):
                    self.head = args[2]
                return subprocess.CompletedProcess([], 0, "", "")
        deployer = Failed(self.config)
        with self.assertRaisesRegex(DeployError, "rollback restored old"):
            deployer.observe()
        self.assertIn(("reset", "--hard", "new"), deployer.commands)
        self.assertIn(("reset", "--hard", "old"), deployer.commands)
        self.assertEqual(deployer.head, "old")
        self.assertEqual(
            json.loads(self.config.deployment_file.read_text())
            ["deployed_commit"], "a" * 40)

    def test_partial_candidate_reset_restores_exact_prior_commit(self):
        class PartialReset(Deployer):
            validations = iter(["old", "old"])
            head = "old"
            def validate_checkout(self): return next(self.validations)
            def fetch_candidate(self): return "new"
            def gate_candidate(self, candidate): pass
            def active_planning_jobs(self): return 0
            def port_owner(self): return 111
            def service_environment(self): return {}
            def stop_owner(self, pid): self.events = ["stop"]
            def start_service(self):
                self.events.append("restart")
                return Process()
            def prove(self, process): self.events.append("prove")
            def _output(self, *args, **kwargs):
                if args == ("rev-parse", "HEAD"):
                    return self.head
                if args[0] == "status":
                    return ""
                return super()._output(*args, **kwargs)
            def git(self, *args, **kwargs):
                self.events.append(" ".join(args))
                if args[:2] == ("reset", "--hard"):
                    self.head = args[2]
                    if args[2] == "new":
                        raise DeployError("partial reset")
                return subprocess.CompletedProcess([], 0, "", "")
        deployer = PartialReset(self.config)
        with self.assertRaisesRegex(DeployError, "rollback restored old"):
            deployer.observe()
        self.assertEqual(deployer.head, "old")
        self.assertEqual(
            deployer.events,
            ["stop", "reset --hard new", "reset --hard old",
             "restart", "prove"])

    def test_failed_candidate_is_reaped_before_checkout_rollback(self):
        events = []
        class Delayed(Process):
            def terminate(self):
                events.append("terminate")
            def wait(self, timeout=None):
                events.append(f"wait:{timeout}")
                self.returncode = -15
                return self.returncode
        process = Delayed()
        deployer = Deployer(self.config, sleep=lambda _: None)
        owners = iter([process.pid, None])
        deployer.port_owner = lambda: next(owners)
        deployer.terminate_candidate(process)
        self.assertEqual(events, ["terminate", "wait:5"])

    def _green_deployer(self):
        class Green(Deployer):
            old = "a" * 40
            new = "b" * 40
            validations = iter([old, old])
            head = old
            def validate_checkout(self): return next(self.validations)
            def fetch_candidate(self): return self.new
            def gate_candidate(self, candidate): pass
            def active_planning_jobs(self): return 0
            def port_owner(self): return 111
            def service_environment(self): return {}
            def stop_owner(self, pid): pass
            def start_service(self): return Process()
            def prove(self, process): pass
            def _output(self, *args, **kwargs):
                if args == ("rev-parse", "HEAD"):
                    return self.head
                if args[0] == "status":
                    return ""
                return super()._output(*args, **kwargs)
            def git(self, *args, **kwargs):
                if args[:2] == ("reset", "--hard"):
                    self.head = args[2]
                return subprocess.CompletedProcess([], 0, "", "")
        return Green(self.config)

    def test_green_candidate_deploys_and_records(self):
        result = self._green_deployer().observe()
        self.assertEqual(result["status"], "deployed")
        self.assertEqual(result["checkout"], str(self.repo))
        self.assertEqual(json.loads(self.config.deployment_file.read_text())
                         ["deployed_commit"], "b" * 40)
        assurance = result["gate"]["assurance"]
        self.assertEqual(assurance["schema"], "agentos.assurance-suite.v2")
        self.assertEqual(assurance["baseline"]["commit"], "a" * 40)
        self.assertTrue(assurance["ok"])

    def test_lowered_floor_defers_without_gate_parking_checkout_or_service_changes(self):
        deployer = self._green_deployer()
        deployer.gate_candidate = mock.Mock(side_effect=AssertionError("floor must hold before gate"))
        deployer.stop_owner = mock.Mock()
        deployer.start_service = mock.Mock()
        before = self.config.deployment_file.read_bytes()
        floors = {deployer.old: {"lowered": 3, "removed": 1}, deployer.new: {"lowered": 2}}
        with mock.patch("agentos.assurance_suite._git", side_effect=lambda root, *args:
                        committed_assurance_git(root, *args, floors=floors)):
            result = deployer.observe()
        self.assertEqual((result["status"], result["reason"]), ("deferred", "assurance_floor_lowered"))
        self.assertEqual(result["floor_drops"], ["lowered", "removed"])
        self.assertFalse(result["assurance"]["ok"])
        self.assertEqual(deployer.head, deployer.old)
        self.assertEqual(self.config.deployment_file.read_bytes(), before)
        deployer.gate_candidate.assert_not_called()
        deployer.stop_owner.assert_not_called()
        deployer.start_service.assert_not_called()

    def test_floor_acceptance_requires_exact_commit_and_every_dropped_class(self):
        floors = {"a" * 40: {"lowered": 3, "removed": 1}, "b" * 40: {"lowered": 2}}
        path = self.state / "assurance-floor-acceptance.json"
        acceptances = [
            {"commit": "c" * 40, "classes": ["lowered", "removed"]},
            {"commit": "b" * 40, "classes": ["lowered"]},
            {"commit": "b" * 40, "classes": "lowered,removed"},
            {"commit": "b" * 40, "classes": ["lowered", 1]},
            [], "invalid json", {"commit": "b" * 40, "classes": ["lowered", "removed"]}]
        for acceptance in acceptances:
            with self.subTest(acceptance=acceptance):
                deployer = self._green_deployer()
                gate = mock.Mock(wraps=deployer.gate_candidate)
                deployer.gate_candidate = gate
                path.write_text(acceptance if isinstance(acceptance, str) else json.dumps(acceptance))
                with mock.patch("agentos.assurance_suite._git", side_effect=lambda root, *args:
                                committed_assurance_git(root, *args, floors=floors)):
                    result = deployer.observe()
                if acceptance == acceptances[-1]:
                    self.assertEqual(result["status"], "deployed")
                    self.assertTrue(result["gate"]["assurance"]["ok"])
                    self.assertEqual(result["gate"]["assurance"]["baseline"]["accepted_floor_drops"],
                                     ["lowered", "removed"])
                    gate.assert_called_once_with(deployer.new)
                else:
                    self.assertEqual(result["reason"], "assurance_floor_lowered")
                    gate.assert_not_called()

    def test_unreadable_release_commit_defers_with_git_error_without_parking(self):
        for unreadable in ("a" * 40, "b" * 40):
            with self.subTest(commit=unreadable):
                deployer = self._green_deployer()
                deployer.gate_candidate = mock.Mock()
                before = self.config.deployment_file.read_bytes()
                def git(root, *args):
                    if args[0] == "rev-parse" and args[-1].startswith(unreadable):
                        raise subprocess.CalledProcessError(128, ["git", *args],
                                                            stderr=b"fatal: unreadable release object")
                    return committed_assurance_git(root, *args)
                with mock.patch("agentos.assurance_suite._git", side_effect=git):
                    result = deployer.observe()
                self.assertEqual(result["reason"], "assurance_floor_unreadable")
                self.assertIn("fatal: unreadable release object", result["detail"])
                self.assertEqual(deployer.head, deployer.old)
                self.assertEqual(self.config.deployment_file.read_bytes(), before)
                deployer.gate_candidate.assert_not_called()

    def test_prove_returns_health_facts_on_success(self):
        """The restart health proof hands back the facts a deploy Receipt
        must carry — the candidate's build/policy/schema identity and the
        readiness observation that proved it — not just a bare pass."""
        expectations = candidate_expectations()
        readiness = ready_payload("a" * 40, "a" * 40,
                                  expectations["policy_digest"],
                                  expectations["graph_schema_version"])
        deployer = self._proving_deployer(expectations, readiness)
        health = deployer.prove(Process())
        self.assertEqual(health["commit"], "a" * 40)
        self.assertEqual(health["tree"], "a" * 40)
        self.assertEqual(health["policy_digest"],
                         expectations["policy_digest"])
        self.assertEqual(health["graph_schema_version"],
                         expectations["graph_schema_version"])
        self.assertEqual(health["healthy_execution_engines"], 1)
        self.assertEqual(health["latency_slo"], "met")

    def test_deployed_cycle_invokes_receipt_attribution_with_health_facts(self):
        """A landed deploy resolves the newly-live range to missions using
        the health facts prove() just observed, and surfaces the outcome
        (recorded/skipped) in the cycle result so it lands in the deploy
        log."""
        class Green(Deployer):
            old = "a" * 40
            new = "b" * 40
            validations = iter([old, old])
            head = old
            def validate_checkout(self): return next(self.validations)
            def fetch_candidate(self): return self.new
            def gate_candidate(self, candidate): pass
            def active_planning_jobs(self): return 0
            def port_owner(self): return 111
            def service_environment(self): return {}
            def stop_owner(self, pid): pass
            def start_service(self): return Process()
            def prove(self, process):
                return {"commit": self.new, "policy_digest": "sha256:x"}
            def _output(self, *args, **kwargs):
                if args == ("rev-parse", "HEAD"):
                    return self.head
                if args[0] == "status":
                    return ""
                return super()._output(*args, **kwargs)
            def git(self, *args, **kwargs):
                if args[:2] == ("reset", "--hard"):
                    self.head = args[2]
                return subprocess.CompletedProcess([], 0, "", "")

        deployer = Green(self.config)
        captured = {}
        canned = {"recorded": [{"mission": "m1"}], "skipped": []}
        def fake_record(previous, candidate, health):
            captured.update(previous=previous, candidate=candidate,
                            health=health)
            return canned
        deployer.record_deploy_receipts = fake_record

        result = deployer.observe()
        self.assertEqual(result["status"], "deployed")
        self.assertEqual(captured["previous"], "a" * 40)
        self.assertEqual(captured["candidate"], "b" * 40)
        self.assertEqual(captured["health"],
                         {"commit": "b" * 40, "policy_digest": "sha256:x"})
        self.assertEqual(result["deploy_receipts"], canned)

    @staticmethod
    def _ssh_host_entry(name):
        return {"name": name, "destination": f"runner@{name}",
                "repository_path": "/srv/agent-os", "engines": ["codex"],
                "os": "darwin", "architecture": "arm64", "version": "15.6",
                "capabilities": ["git"]}

    class _FakeSyncTransport:
        """Records every run argv and answers git subcommands from a script
        keyed by (host, subcommand); an exception value is raised."""
        def __init__(self, script=None, events=None):
            self.calls = []
            self.script = script or {}
            self.events = events

        def run(self, host, argv, *, timeout=30, leg="transfer"):
            self.calls.append((host.name, list(argv)))
            if self.events is not None:
                self.events.append(("run", host.name, argv[3]))
            outcome = self.script.get((host.name, argv[3]))
            if isinstance(outcome, BaseException):
                raise outcome
            return {"exit_code": 0, "stdout": outcome or "", "stderr": ""}

    def _sync_deployer(self, transport, events):
        class Green(Deployer):
            candidate = "b" * 40

            def __init__(self, config):
                super().__init__(config)
                self.checkouts = iter(["a" * 40, "a" * 40])
                self.head = "a" * 40

            def validate_checkout(self):
                return next(self.checkouts)

            def fetch_candidate(self):
                return self.candidate

            def gate_candidate(self, commit):
                return None

            def active_planning_jobs(self):
                return 0

            def port_owner(self):
                return 111

            def service_environment(self):
                return {}

            def stop_owner(self, pid):
                return None

            def start_service(self):
                return Process()

            def prove(self, process):
                return None

            def record(self, commit):
                events.append("record")

            def _remote_transport(self):
                return transport

            def _output(self, *args, **kwargs):
                if args[0] == "status":
                    return ""
                if args == ("rev-parse", "HEAD"):
                    return self.head
                return super()._output(*args, **kwargs)

            def git(self, *args, **kwargs):
                if args[:2] == ("reset", "--hard"):
                    self.head = args[2]
                return subprocess.CompletedProcess([], 0, "", "")

        return Green(self.config)

    def test_deployed_cycle_fast_forwards_ssh_checkouts_after_record(self):
        candidate = "b" * 40
        (self.state / "hosts.json").write_text(json.dumps({"hosts": [
            self._ssh_host_entry("studio"), self._ssh_host_entry("current")]}))
        events = []
        transport = self._FakeSyncTransport({
            ("studio", "merge"): "Updating a..b\nFast-forward\n",
            ("studio", "rev-parse"): candidate + "\n",
            ("current", "merge"): "Already up to date.\n",
            ("current", "rev-parse"): candidate + "\n",
        }, events=events)
        result = self._sync_deployer(transport, events).observe()
        self.assertEqual(result["status"], "deployed")
        entries = {entry["host"]: entry
                   for entry in result["remote_checkouts"]}
        self.assertEqual(entries["studio"], {
            "host": "studio", "status": "fast_forwarded", "reason": None,
            "commit": candidate})
        self.assertEqual(entries["current"], {
            "host": "current", "status": "current", "reason": None,
            "commit": candidate})
        # The sync runs only after the deployed commit has been recorded.
        run_events = [event for event in events if event != "record"]
        self.assertEqual(events.index("record"), 0)
        self.assertEqual(events[1:], run_events)
        studio_argv = [argv for name, argv in transport.calls
                       if name == "studio"]
        self.assertEqual([argv[3:] for argv in studio_argv], [
            ["status", "--porcelain", "--untracked-files=no"],
            ["fetch", "--quiet", "origin"],
            ["merge", "--ff-only", candidate],
            ["rev-parse", "HEAD"]])

    def test_dirty_remote_checkout_is_parked_without_fetch_or_merge(self):
        (self.state / "hosts.json").write_text(json.dumps(
            {"hosts": [self._ssh_host_entry("studio")]}))
        transport = self._FakeSyncTransport({
            ("studio", "status"): " M agentos/deploy.py\n"})
        result = self._sync_deployer(transport, []).observe()
        self.assertEqual(result["status"], "deployed")
        self.assertEqual(result["remote_checkouts"], [{
            "host": "studio", "status": "parked",
            "reason": "checkout_dirty", "commit": None}])
        sent = [argv[3] for _, argv in transport.calls]
        self.assertEqual(sent, ["status"])

    def test_diverged_remote_checkout_is_parked_and_never_forced(self):
        from agentos.runner.remote import RemoteError, TransportFailure
        (self.state / "hosts.json").write_text(json.dumps(
            {"hosts": [self._ssh_host_entry("studio")]}))
        transport = self._FakeSyncTransport({
            ("studio", "merge"): RemoteError(TransportFailure.process_exit(
                code="remote.git_rejected", host="studio", leg="transfer",
                exit_code=1, stderr="non-fast-forward"))})
        result = self._sync_deployer(transport, []).observe()
        self.assertEqual(result["status"], "deployed")
        self.assertEqual(result["remote_checkouts"], [{
            "host": "studio", "status": "parked",
            "reason": "checkout_diverged", "commit": None}])
        sent = [argv[3] for _, argv in transport.calls]
        self.assertEqual(sent, ["status", "fetch", "merge"])
        tokens = [token for _, argv in transport.calls for token in argv]
        self.assertFalse(
            {"reset", "checkout", "--hard", "--force"} & set(tokens))

    def _unreachable_at(self, step):
        """Deploy once with the host unreachable at ``step``; assert the
        cycle still deployed and the host parked with the transport code,
        and return the git subcommands sent."""
        from agentos.runner.remote import RemoteError, TransportFailure
        (self.state / "hosts.json").write_text(json.dumps(
            {"hosts": [self._ssh_host_entry("studio")]}))
        transport = self._FakeSyncTransport({
            ("studio", step): RemoteError(TransportFailure.process_exit(
                code="remote.connection_unavailable", host="studio",
                leg="transfer", exit_code=255))})
        result = self._sync_deployer(transport, []).observe()
        self.assertEqual(result["status"], "deployed")
        self.assertEqual(result["remote_checkouts"], [{
            "host": "studio", "status": "parked",
            "reason": "remote.connection_unavailable", "commit": None}])
        return [argv[3] for _, argv in transport.calls]

    def test_unreachable_remote_checkout_parks_and_cycle_still_deploys(self):
        self.assertEqual(self._unreachable_at("status"), ["status"])

    def test_unreachable_during_merge_keeps_transport_code(self):
        self.assertEqual(self._unreachable_at("merge"),
                         ["status", "fetch", "merge"])

    def test_unreachable_during_fetch_keeps_transport_code_and_skips_merge(
            self):
        self.assertEqual(self._unreachable_at("fetch"), ["status", "fetch"])

    def test_checkout_sync_never_contacts_fly_hosts(self):
        from tests.test_fly_exec import fly_entry
        (self.state / "hosts.json").write_text(json.dumps(
            {"hosts": [fly_entry("/srv/agent-os")]}))
        transport = self._FakeSyncTransport()
        result = self._sync_deployer(transport, []).observe()
        self.assertEqual(result["status"], "deployed")
        self.assertEqual(result["remote_checkouts"], [])
        self.assertEqual(transport.calls, [])

    def test_unchanged_and_deferred_cycles_never_touch_remote_transport(self):
        transport = self._FakeSyncTransport()

        class Unchanged(Deployer):
            def validate_checkout(self): return "a" * 40
            def fetch_candidate(self): return "a" * 40
            def discard_candidate_stage(self, candidate): pass
            def port_owner(self): return 111
            def _remote_transport(self): return transport

        class Deferred(Deployer):
            def validate_checkout(self): return "a" * 40
            def fetch_candidate(self): return "b" * 40
            def _candidate_failure(self, candidate):
                return {"commit": candidate, "detail": "red",
                        "failed_at": 1.0}
            def _flake_rerun_rescues(self, *args): return None
            def _remote_transport(self): return transport

        self.assertEqual(Unchanged(self.config).observe()["status"],
                         "unchanged")
        outcome = Deferred(self.config).observe()
        self.assertEqual(outcome["status"], "deferred")
        self.assertEqual(outcome["reason"], "candidate_gate_failed")
        self.assertEqual(transport.calls, [])

    def test_generated_launch_agent_uses_absolute_paths_and_durable_logs(self):
        module = load_installer()
        data = module.launch_agent(self.repo.resolve(), self.python,
                                   self.state.resolve(), 75, env={
                                       "AGENTOS_DISABLED_ENGINES": "claude",
                                       "AGENTOS_ENGINE_SLOTS": "codex=3",
                                   })
        encoded = plistlib.dumps(data)
        decoded = plistlib.loads(encoded)
        self.assertEqual(decoded["StartInterval"], 75)
        self.assertTrue(decoded["RunAtLoad"])
        self.assertEqual(decoded["Umask"], 0o077)
        # Background QoS confines the gate to efficiency cores and starved
        # timing-sensitive suites 4-5x (five red deploy gates, 2026-07-28).
        self.assertEqual(decoded["ProcessType"], "Standard")
        self.assertEqual(decoded["WorkingDirectory"], str(self.repo.resolve()))
        self.assertIn(str(self.state / "logs"), decoded["StandardOutPath"])
        self.assertEqual(decoded["ProgramArguments"][0], str(self.python))
        self.assertEqual(decoded["ProgramArguments"][1:3], ["-B", "-m"])
        self.assertEqual(
            decoded["EnvironmentVariables"]["PYTHONDONTWRITEBYTECODE"], "1")
        self.assertEqual(
            decoded["EnvironmentVariables"]["AGENTOS_DISABLED_ENGINES"],
            "claude")
        self.assertEqual(
            decoded["EnvironmentVariables"]["AGENTOS_ENGINE_SLOTS"], "codex=3")

    def test_machine_lock_refuses_a_second_deploy_owner(self):
        self.config.state_root.mkdir(parents=True, exist_ok=True)
        with self.config.transaction_lock.open("w") as owner:
            fcntl.flock(owner.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaisesRegex(DeployError, "owns the deploy lock"):
                deploy_once(self.config)
            installer = load_installer()
            with self.assertRaisesRegex(SystemExit, "deployment is active"):
                with installer.deployment_transaction(self.config.state_root):
                    self.fail("installer must not overlap a deploy")

    def test_a_release_driver_shares_the_deploy_lock_with_retries_and_excludes_other_drivers(self):
        with deployment_transaction(self.config):
            self.assertEqual(retry_attempt(self.state), "committed")
            with self.assertRaisesRegex(DeployError, "owns the deploy lock"):
                deploy_once(self.config)
            with self.assertRaisesRegex(SystemExit, "deployment is active"):
                with load_installer().deployment_transaction(self.config.state_root):
                    self.fail("installer must not overlap a deploy")

    def test_installer_uses_attested_detached_checkout_not_dirty_human_tree(self):
        module = load_installer()
        root = Path(self.temp.name)
        human = root / "human"
        human.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "main", human], check=True)
        subprocess.run(
            ["git", "-C", human, "config", "user.email", "test@example.test"],
            check=True)
        subprocess.run(
            ["git", "-C", human, "config", "user.name", "Test"], check=True)
        tracked = human / "tracked.txt"
        tracked.write_text("first\n")
        subprocess.run(["git", "-C", human, "add", "."], check=True)
        subprocess.run(
            ["git", "-C", human, "commit", "-qm", "first"], check=True)
        subprocess.run(
            ["git", "-C", human, "remote", "add", "origin",
             str(root / "origin.git")], check=True)
        attested = subprocess.run(
            ["git", "-C", human, "rev-parse", "HEAD"], check=True,
            text=True, capture_output=True).stdout.strip()
        deploy_state = root / "deploy-state"
        deploy_state.mkdir()
        (deploy_state / "continuous-deploy.json").write_text(json.dumps({
            "deployed_commit": attested,
        }))

        tracked.write_text("second\n")
        subprocess.run(["git", "-C", human, "add", "."], check=True)
        subprocess.run(
            ["git", "-C", human, "commit", "-qm", "second"], check=True)
        dirty = human / "owner-notes.txt"
        dirty.write_text("do not touch\n")

        checkout = module.prepare_deploy_checkout(human, deploy_state)
        self.assertEqual(
            checkout, deploy_state.resolve() / DEPLOY_CHECKOUT_NAME)
        self.assertEqual(
            subprocess.run(
                ["git", "-C", checkout, "rev-parse", "HEAD"], check=True,
                text=True, capture_output=True).stdout.strip(),
            attested)
        self.assertNotEqual(
            subprocess.run(
                ["git", "-C", checkout, "symbolic-ref", "-q", "HEAD"],
                check=False).returncode, 0)
        self.assertEqual(dirty.read_text(), "do not touch\n")
        self.assertIn(
            "owner-notes.txt",
            subprocess.run(
                ["git", "-C", human, "status", "--porcelain"], check=True,
                text=True, capture_output=True).stdout)
        config = DeployConfig(checkout, self.python, deploy_state.resolve())
        self.assertEqual(Deployer(config).validate_checkout(), attested)
        attestation = json.loads(
            (deploy_state / "continuous-deploy.json").read_text())
        self.assertEqual(attestation["schema"], 1)
        self.assertEqual(attestation["source_repository"], str(human.resolve()))
        self.assertEqual(
            attestation["remote"],
            {"name": "origin", "url": str(root / "origin.git")})
        self.assertEqual(
            module.prepare_deploy_checkout(human, deploy_state), checkout)

        nested_cache = checkout / "package" / "__pycache__"
        nested_cache.mkdir(parents=True)
        (nested_cache / "module.cpython-313.pyc").write_bytes(b"cache")
        loose_cache = checkout / "orphan.pyc"
        loose_cache.write_bytes(b"cache")
        outside = root / "outside-cache"
        outside.mkdir()
        outside_cache = outside / "preserve.pyc"
        outside_cache.write_bytes(b"outside")
        (checkout / "linked" / "__pycache__").parent.mkdir()
        (checkout / "linked" / "__pycache__").symlink_to(
            outside, target_is_directory=True)

        self.assertEqual(
            module.prepare_deploy_checkout(human, deploy_state), checkout)
        self.assertFalse(nested_cache.exists())
        self.assertFalse(loose_cache.exists())
        self.assertFalse((checkout / "linked" / "__pycache__").exists())
        self.assertEqual(outside_cache.read_bytes(), b"outside")

        driver_cache = checkout / "driver" / "__pycache__"
        driver_cache.mkdir(parents=True)
        (driver_cache / "observe.pyc").write_bytes(b"cache")
        deployer = Deployer(
            DeployConfig(checkout, self.python, deploy_state.resolve()))
        with mock.patch.object(
                deployer, "fetch_candidate", return_value=attested) as fetch, \
                mock.patch.object(deployer, "port_owner", return_value=111):
            result = deployer.observe()
        self.assertEqual(result["status"], "unchanged")
        self.assertFalse(driver_cache.exists())
        fetch.assert_called_once_with()

        launch_calls = []

        def install_run(command, **kwargs):
            if command[0] == "launchctl":
                launch_calls.append(command)
                return subprocess.CompletedProcess(command, 0, "", "")
            return subprocess.run(command, **kwargs)

        with mock.patch.dict(
                os.environ, {"AGENTOS_DISABLED_ENGINES": "claude"}):
            plist = module.install(
                human, Path(sys.executable), deploy_state, interval=60,
                home=root / "home", run=install_run)
        installed = plistlib.loads(plist.read_bytes())
        self.assertEqual(installed["WorkingDirectory"], str(checkout))
        self.assertEqual(
            installed["ProgramArguments"][
                installed["ProgramArguments"].index("--repo") + 1],
            str(checkout))
        self.assertEqual(
            installed["EnvironmentVariables"]["AGENTOS_DISABLED_ENGINES"],
            "claude")
        self.assertEqual(
            [call[1] for call in launch_calls], ["bootout", "bootstrap"])
        common = subprocess.run(
            ["git", "-C", human, "rev-parse", "--path-format=absolute",
             "--git-common-dir"], check=True, text=True,
            capture_output=True).stdout.strip()
        (Path(common) / "info" / "exclude").write_text("ignored.cache\n")
        dirt_cases = (
            ("tracked modification", checkout / "tracked.txt"),
            ("ordinary untracked file", checkout / "ordinary.txt"),
            ("other ignored artifact", checkout / "ignored.cache"),
        )
        for label, dirt in dirt_cases:
            with self.subTest(label):
                dirt.write_text("must fail closed\n")
                with self.assertRaisesRegex(SystemExit, "dirty"):
                    module.prepare_deploy_checkout(human, deploy_state)
                if dirt.name == "tracked.txt":
                    subprocess.run(
                        ["git", "-C", checkout, "restore", "tracked.txt"],
                        check=True)
                else:
                    dirt.unlink()

    def test_reinstall_preserves_runtime_contract_and_is_failure_atomic(self):
        module = load_installer()
        root = Path(self.temp.name)
        home = root / "home"
        path = module.plist_path(home)
        path.parent.mkdir(parents=True)
        preserved = {
            "AGENTOS_DISABLED_ENGINES": "claude",
            "AGENTOS_BRAIN_TRANSPORT": "codex",
            "AGENTOS_BRAIN_MODEL": "gpt-5.6-luna",
            "AGENTOS_BRAIN_EFFORT": "high",
            "AGENTOS_APNS_KEY_PATH": str(root / "AuthKey.p8"),
            "AGENTOS_APNS_KEY_ID": "KEY123",
            "AGENTOS_APNS_TEAM_ID": "TEAM123",
            "AGENTOS_REPO_SLOTS": "default=2",
        }
        prior = plistlib.dumps(module.launch_agent(
            self.repo, Path(sys.executable), self.state, 60, env=preserved))
        path.write_bytes(prior)
        calls = []
        def failed_bootstrap(command, **kwargs):
            calls.append(command)
            if command[1] == "bootstrap" and sum(
                    call[1] == "bootstrap" for call in calls) == 1:
                raise subprocess.CalledProcessError(5, command)
            return subprocess.CompletedProcess(command, 0, "", "")
        with mock.patch.object(
                module, "prepare_deploy_checkout", return_value=self.repo), \
                mock.patch.dict(os.environ, {}, clear=True):
            with self.assertRaisesRegex(SystemExit, "prior plist restored"):
                module.install(
                    self.source, Path(sys.executable), self.state,
                    interval=90, home=home, run=failed_bootstrap)
        self.assertEqual(path.read_bytes(), prior)
        self.assertEqual(
            [call[1] for call in calls],
            ["bootout", "bootstrap", "bootout", "bootstrap"])
        self.assertEqual(
            plistlib.loads(path.read_bytes())["EnvironmentVariables"],
            {**preserved, "PYTHONDONTWRITEBYTECODE": "1"})
        with self.assertRaisesRegex(SystemExit, "must be an absolute path"):
            module.launch_agent(
                self.repo, Path(sys.executable), self.state, env={
                    "AGENTOS_APNS_KEY_PATH": "relative-key.p8",
                })

    def test_reinstall_bootout_failure_restores_and_rebootstraps_prior(self):
        module = load_installer()
        root = Path(self.temp.name)
        home = root / "home"
        path = module.plist_path(home)
        path.parent.mkdir(parents=True)
        prior = plistlib.dumps(module.launch_agent(
            self.repo, Path(sys.executable), self.state, 60))
        path.write_bytes(prior)
        calls = []
        def failed_bootout(command, **kwargs):
            calls.append(command)
            failure = command[1] == "bootout" and len(calls) == 1
            return subprocess.CompletedProcess(
                command, 9 if failure else 0, "", "unload failed" if failure else "")
        with mock.patch.object(
                module, "prepare_deploy_checkout", return_value=self.repo):
            with self.assertRaisesRegex(
                    SystemExit, "restored and re-bootstrapped"):
                module.install(
                    self.source, Path(sys.executable), self.state,
                    interval=90, home=home, run=failed_bootout)
        self.assertEqual(path.read_bytes(), prior)
        self.assertEqual(
            [call[1] for call in calls],
            ["bootout", "bootout", "bootstrap"])

    def test_first_install_bootstrap_failure_unloads_and_removes_new_job(self):
        module = load_installer()
        root = Path(self.temp.name)
        home = root / "home"
        calls = []
        def failed_bootstrap(command, **kwargs):
            calls.append(command)
            if command[1] == "bootstrap":
                raise subprocess.CalledProcessError(5, command)
            return subprocess.CompletedProcess(command, 0, "", "")
        with mock.patch.object(
                module, "prepare_deploy_checkout", return_value=self.repo):
            with self.assertRaisesRegex(SystemExit, "new plist removed"):
                module.install(
                    self.source, Path(sys.executable), self.state,
                    interval=60, home=home, run=failed_bootstrap)
        self.assertFalse(module.plist_path(home).exists())
        self.assertEqual(
            [call[1] for call in calls],
            ["bootout", "bootstrap", "bootout"])

    def test_installer_rejects_wrong_or_dirty_exact_target_without_mutation(self):
        module = load_installer()
        root = Path(self.temp.name)
        human = root / "human-source"
        human.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "main", human], check=True)
        subprocess.run(
            ["git", "-C", human, "config", "user.email", "test@example.test"],
            check=True)
        subprocess.run(
            ["git", "-C", human, "config", "user.name", "Test"], check=True)
        (human / "tracked.txt").write_text("content\n")
        subprocess.run(["git", "-C", human, "add", "."], check=True)
        subprocess.run(
            ["git", "-C", human, "commit", "-qm", "initial"], check=True)
        subprocess.run(
            ["git", "-C", human, "remote", "add", "origin",
             str(root / "origin.git")], check=True)
        state = root / "wrong-state"
        target = state / DEPLOY_CHECKOUT_NAME
        target.mkdir(parents=True)
        marker = target / "owner-file.txt"
        marker.write_text("preserve\n")
        with self.assertRaises(SystemExit):
            module.prepare_deploy_checkout(human, state)
        self.assertEqual(marker.read_text(), "preserve\n")


class ReleaseWaitsOnBuildTests(unittest.TestCase):
    """2026-11-23: a release held for Build 01M84T1531 refused that Build's retry until the 6 h cap."""

    def setUp(self):
        from agentos import core_release
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.state = Path(directory.name)
        self.enterContext(mock.patch.dict(os.environ, {"AGENTOS_STATE_ROOT": str(self.state)}))
        (self.state / core_release.PENDING_NAME).write_text("{}")
        self.hold({"commit": "a" * 40, "deployed": "b" * 40, "since": time.time()})
        self.busy = self.enterContext(mock.patch("agentos.storage.deploy_state.busy", return_value=["01MBUILD"]))

    def hold(self, hold):
        from agentos import core_release, policy as policy_mod
        path = policy_mod.policy_path(self.state).parent / "continuous-deploy.json"
        path.write_text(json.dumps({core_release.IDLE_HOLD_KEY: hold} if hold is not None else {}))

    def test_the_build_a_held_release_waits_on_may_retry(self):
        self.assertEqual(retry_attempt(self.state, "01MBUILD"), "committed")

    def test_every_other_retry_still_waits_for_the_release(self):
        pending = "retry_pipeline.core_release_pending"
        self.assertEqual(retry_attempt(self.state, "01MOTHER"), pending, "the release does not wait on it")
        self.assertEqual(retry_attempt(self.state), pending, "no Build named")
        self.hold(None)
        self.assertEqual(retry_attempt(self.state, "01MBUILD"), pending, "the release is not held for work")
        (self.state / "continuous-deploy.json").write_text("not json")
        self.assertEqual(retry_attempt(self.state, "01MBUILD"), pending, "unreadable state")

    def test_no_pending_release_needs_no_check(self):
        from agentos import core_release
        (self.state / core_release.PENDING_NAME).unlink()
        self.assertEqual(retry_attempt(self.state, "01MOTHER"), "committed")
        self.busy.assert_not_called()


class ManualDeployScriptTests(unittest.TestCase):
    """tools/deploy.sh is a thin wrapper that delegates to `agentos
    deploy-once` (agentos/deploy.py). Execute it against stub tmux/python3
    binaries; no host git, service, or graph is ever touched -- the real
    activation/proof/evidence/rollback authority is exercised separately by
    ContinuousDeployTests against the Deployer it delegates to."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.bin = root / "bin"
        self.state = root / "state"
        self.deploy_checkout = self.state / "deploy-checkout"
        self.bin.mkdir()
        self.deploy_checkout.mkdir(parents=True)
        self.log = root / "commands.log"
        self._fake("tmux", '''#!/bin/sh
echo "tmux $*" >> "$FAKE_LOG"
[ "${FAKE_SESSION:-agents}" = FAIL ] && exit 1
printf '%s\n' "${FAKE_SESSION:-agents}"
''')
        self._fake("python3", '''#!/bin/sh
{
  printf 'CALL\n'
  printf 'CWD=%s\n' "$(pwd)"
  for a in "$@"; do printf 'ARG=%s\n' "$a"; done
  printf 'ENV_DISABLED=%s\n' "${AGENTOS_DISABLED_ENGINES-<unset>}"
  printf 'ENV_ADMISSION=%s\n' "${AGENTOS_ADMISSION-<unset>}"
  printf 'ENV_ENGINE_SLOTS=%s\n' "${AGENTOS_ENGINE_SLOTS-<unset>}"
  printf 'ENV_REPO_SLOTS=%s\n' "${AGENTOS_REPO_SLOTS-<unset>}"
  printf 'END\n'
} >> "$FAKE_LOG"
printf '%s' "${FAKE_STDOUT:-}"
printf '%s' "${FAKE_STDERR:-}" >&2
exit "${FAKE_EXIT:-0}"
''')
        self.env = {
            **os.environ,
            "PATH": f"{self.bin}:{os.environ['PATH']}",
            "TMUX": "fake",
            "FAKE_LOG": str(self.log),
            "AGENTOS_DEPLOY_STATE_ROOT": str(self.state),
        }

    def tearDown(self):
        self.temp.cleanup()

    def _fake(self, name, body):
        path = self.bin / name
        path.write_text(body)
        path.chmod(0o755)

    def run_deploy(self, *, cwd=None, **changes):
        env = {**self.env, **{key: str(value) for key, value in changes.items()}}
        return subprocess.run([str(ROOT / "tools/deploy.sh")], env=env,
                              cwd=cwd, text=True, capture_output=True)

    def calls(self):
        """Parsed CALL/END blocks the fake python3 appended to FAKE_LOG."""
        if not self.log.exists():
            return []
        blocks, current = [], None
        for line in self.log.read_text().splitlines():
            if line == "CALL":
                current = {"args": []}
            elif line == "END":
                blocks.append(current)
                current = None
            elif current is not None and line.startswith("ARG="):
                current["args"].append(line[len("ARG="):])
            elif current is not None and "=" in line:
                key, _, value = line.partition("=")
                current[key] = value
        return blocks

    def test_successful_call_delegates_and_propagates_output_and_status(self):
        result = self.run_deploy(FAKE_STDOUT='{"status": "deployed"}\n')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, '{"status": "deployed"}\n')
        self.assertEqual(len(self.calls()), 1)

    def test_exact_argv_binds_python_state_root_and_deploy_checkout(self):
        self.run_deploy()
        [call] = self.calls()
        python = str(self.bin / "python3")
        self.assertEqual(call["args"], [
            "-B", "-m", "agentos", "deploy-once",
            "--repo", str(self.state / "deploy-checkout"),
            "--python", python,
            "--state-root", str(self.state),
        ])

    def test_delegated_call_runs_from_the_attested_deploy_checkout(self):
        other_cwd = Path(self.temp.name) / "somewhere"
        other_cwd.mkdir()
        result = self.run_deploy(cwd=str(other_cwd))
        self.assertEqual(result.returncode, 0, result.stderr)
        [call] = self.calls()
        self.assertEqual(
            Path(call["CWD"]).resolve(), self.deploy_checkout.resolve())

    def test_missing_deploy_checkout_refuses_before_delegation(self):
        self.deploy_checkout.rmdir()
        result = self.run_deploy()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("deploy checkout not available", result.stderr)
        self.assertEqual(self.calls(), [])

    def test_explicit_posture_override_reaches_the_delegated_call(self):
        self.run_deploy(AGENTOS_ADMISSION="pessimistic",
                        AGENTOS_DISABLED_ENGINES="hermes,grok",
                        AGENTOS_ENGINE_SLOTS="codex=9")
        [call] = self.calls()
        self.assertEqual(call["ENV_ADMISSION"], "pessimistic")
        self.assertEqual(call["ENV_DISABLED"], "hermes,grok")
        self.assertEqual(call["ENV_ENGINE_SLOTS"], "codex=9")
        # Not overridden by the caller: the checked-in default still exports.
        self.assertEqual(call["ENV_REPO_SLOTS"], "default=5")

    def test_unset_posture_leaves_engine_slots_to_the_registry(self):
        self.run_deploy()
        [call] = self.calls()
        self.assertEqual(call["ENV_ADMISSION"], "")
        self.assertEqual(call["ENV_DISABLED"], "hermes")
        self.assertEqual(call["ENV_ENGINE_SLOTS"], "<unset>")
        self.assertEqual(call["ENV_REPO_SLOTS"], "default=5")

    def test_nonzero_result_propagates_without_further_action(self):
        result = self.run_deploy(
            FAKE_EXIT=3, FAKE_STDERR="deploy-once: candidate gate failed\n")
        self.assertEqual(result.returncode, 3)
        self.assertIn("candidate gate failed", result.stderr)
        self.assertEqual(len(self.calls()), 1)

    def test_login_refusal_precedes_delegation(self):
        result = self.run_deploy(TMUX="")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.calls(), [])

    def test_wrong_tmux_session_refuses_before_delegation(self):
        result = self.run_deploy(FAKE_SESSION="other")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.calls(), [])

    def test_shipped_script_makes_exactly_one_delegated_call(self):
        script = (ROOT / "tools/deploy.sh").read_text()
        self.assertEqual(script.count("-m agentos deploy-once"), 1)
        self.assertIn("exec ", script)

    def test_shipped_script_contains_no_direct_release_machinery(self):
        script = (ROOT / "tools/deploy.sh").read_text()
        self.assertIn("deploy-once", script)
        forbidden = (
            "git push", "test_gate.py", "nohup", "fcntl", "flock",
            "LOCK_EX", "lsof", "curl", "api/v1/readiness", "doctor",
            "put_node", "graph_db_path", "continuous-deploy.lock",
            "kill \"", "kill $", "Event",
        )
        for needle in forbidden:
            self.assertNotIn(
                needle, script,
                f"deploy.sh must not own {needle!r} directly; that is "
                "agentos deploy-once's job")



class GateProcess:
    def __init__(
        self, command, *, returncode=0,
        output="Ran 1 test in 0.001s\n\nOK\n", hangs=False,
    ):
        self.args = command
        self.returncode = None if hangs else returncode
        self.output = output
        self.hangs = hangs
        self.terminated = False
        self.reaped = False
        self.wait_timeouts = []
        self.signals = []

    def poll(self):
        return self.returncode

    def terminate(self):
        self.terminated = True
        self.returncode = -15

    def kill(self):
        self.returncode = -9

    def send_signal(self, sig):
        self.signals.append(sig)

    def wait(self, timeout=None):
        self.wait_timeouts.append(timeout)
        if self.hangs and self.returncode is None:
            raise subprocess.TimeoutExpired(self.args, timeout)
        self.reaped = True
        return self.returncode


COPIED_GATE_TIMEOUT = 120


class ShardedGateTests(unittest.TestCase):
    def setUp(self):
        self.gate = load_test_gate()
        self._prev_scaling = os.environ.get("AGENTOS_GATE_LOAD_SCALING")
        os.environ.pop("AGENTOS_GATE_LOAD_SCALING", None)

    def tearDown(self):
        if self._prev_scaling is None:
            os.environ.pop("AGENTOS_GATE_LOAD_SCALING", None)
        else:
            os.environ["AGENTOS_GATE_LOAD_SCALING"] = self._prev_scaling

    def test_partition_identity_is_stable_complete_and_unique(self):
        lane_map = (("test_a", "test_b"), ("test_c",), ())
        modules = ["test_c", "test_b", "test_a"]
        shards = self.gate.partition_modules(
            modules, 3, lane_map=lane_map)
        self.assertEqual(shards[0][:2], ["test_a", "test_b"])
        self.assertEqual(shards[1][:1], ["test_c"])
        self.assertEqual(
            shards,
            self.gate.partition_modules(
                list(reversed(modules)), 3, lane_map=lane_map),
        )
        assigned = [item for shard in shards for item in shard]
        self.assertCountEqual(assigned, modules)
        self.assertEqual(len(assigned), len(set(assigned)))
        with self.assertRaisesRegex(RuntimeError, "duplicate test"):
            self.gate.partition_modules(
                modules + ["test_a"], 3, lane_map=lane_map)
        with self.assertRaisesRegex(RuntimeError, "duplicate module"):
            self.gate.partition_modules(
                modules, 3,
                lane_map=(("test_a", "test_b"), ("test_c", "test_a"), ()))
        with self.assertRaisesRegex(RuntimeError, "remove missing modules"):
            self.gate.partition_modules(
                modules, 3,
                lane_map=(("test_a", "test_b", "test_gone"),
                          ("test_c",), ()))
        with self.assertRaisesRegex(RuntimeError, "add discovered modules"):
            self.gate.partition_modules(
                modules + ["test_new"], 3, lane_map=lane_map)
        portable = self.gate.partition_modules(
            ["test_new"], 3, lane_map=((), (), ()),
            require_calibration=False)
        self.assertIn(
            "test_new", portable[self.gate._stable_lane("test_new", 3)])

    def test_canonical_lane_map_matches_complete_current_discovery(self):
        modules = self.gate.discover_modules()
        canonical_lanes = self.gate.load_gate_registry().canonical_lanes
        mapped = [module for lane in canonical_lanes for module in lane]
        self.assertTrue(self.gate.requires_calibration())
        self.assertCountEqual(mapped, modules)
        self.assertEqual(
            self.gate.partition_modules(modules, self.gate.SHARD_COUNT),
            [list(lane) for lane in canonical_lanes],
        )

    def _copied_gate_repo(self, base, *, copy_manifest):
        """Build a standalone foreign-origin copy of tools/test_gate.py.

        Shared setup for both the pass case (manifest copied alongside)
        and the fail-closed case (manifest omitted) of the copied-gate
        scenario. Returns the repo root.
        """
        remote = base / "origin.git"
        root = base / "repo"
        subprocess.run(
            ["git", "init", "--bare", "-q", remote], check=True)
        subprocess.run(
            ["git", "init", "-q", "-b", "main", root], check=True)
        subprocess.run(
            ["git", "-C", root, "config", "user.email", "test@example.test"],
            check=True)
        subprocess.run(
            ["git", "-C", root, "config", "user.name", "Test"], check=True)
        (root / "tools").mkdir()
        (root / "tests").mkdir()
        (root / "tools" / "test_gate.py").write_bytes(
            (ROOT / "tools" / "test_gate.py").read_bytes())
        if copy_manifest:
            (root / "tests" / "gate_manifest.json").write_bytes(
                (ROOT / "tests" / "gate_manifest.json").read_bytes())
        (root / "tests" / "test_server.py").write_text(
            "import unittest\n"
            "class T(unittest.TestCase):\n"
            " def test_green(self): self.assertTrue(True)\n")
        subprocess.run(
            ["git", "-C", root, "add", "."], check=True)
        subprocess.run(
            ["git", "-C", root, "commit", "-qm", "foreign"], check=True)
        subprocess.run(
            ["git", "-C", root, "remote", "add", "origin", remote],
            check=True)
        subprocess.run(
            ["git", "-C", root, "push", "-qu", "origin", "main"],
            check=True)
        return root

    def test_copied_gate_does_not_infer_identity_from_test_name(self):
        with tempfile.TemporaryDirectory() as directory:
            root = self._copied_gate_repo(Path(directory), copy_manifest=True)
            # A hang guard, not a speed check: the Linux check cell's slow
            # CPUs took more than 10 s here (2026-11-17, Build 01M7KMD0V7).
            result = subprocess.run(
                [sys.executable, "tools/test_gate.py"], cwd=root,
                capture_output=True, text=True, timeout=COPIED_GATE_TIMEOUT)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("modules=1 shards=10", result.stdout)

    def test_copied_gate_without_manifest_fails_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            root = self._copied_gate_repo(Path(directory), copy_manifest=False)
            # A hang guard, not a speed check: the Linux check cell's slow
            # CPUs took more than 10 s here (2026-11-17, Build 01M7KMD0V7).
            result = subprocess.run(
                [sys.executable, "tools/test_gate.py"], cwd=root,
                capture_output=True, text=True, timeout=COPIED_GATE_TIMEOUT)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("gate manifest missing", result.stderr)
        self.assertIn("gate_manifest.json", result.stderr)

    def test_missing_foreign_origin_main_defaults_to_calibrated(self):
        external = subprocess.CompletedProcess(
            [], 0, "https://example.test/foreign.git\n", "")
        missing = subprocess.CompletedProcess([], 128, "", "missing")
        with mock.patch.object(
                self.gate, "_identity_git",
                side_effect=[external, missing]):
            self.assertTrue(self.gate.requires_calibration())

    def _run(self, codes, outputs=None, **gate_kwargs):
        processes = []
        popen_kwargs = []
        padded_codes = list(codes) + [0] * (
            self.gate.SHARD_COUNT - len(codes)
        )
        padded_outputs = list(outputs or []) + [
            "Ran 1 test in 0.001s\n\nOK\n"
        ] * (self.gate.SHARD_COUNT - len(outputs or []))

        def popen(command, **kwargs):
            popen_kwargs.append(kwargs)
            process = GateProcess(
                command,
                returncode=padded_codes[len(processes)],
                output=padded_outputs[len(processes)],
            )
            kwargs["stdout"].write(process.output.encode())
            kwargs["stdout"].flush()
            processes.append(process)
            return process
        stdout = io.StringIO()
        stderr = io.StringIO()
        lanes = (("test_a",), ("test_b",)) + ((),) * 8
        with mock.patch("sys.stdout", stdout), \
                mock.patch("sys.stderr", stderr):
            result = self.gate.run_gate(
                modules=["test_a", "test_b"],
                shard_count=2,
                popen=popen,
                lane_map=lanes,
                **gate_kwargs,
            )
        return result, processes, popen_kwargs, stdout.getvalue(), stderr.getvalue()

    def test_success_aggregation_and_failing_or_signaled_shard(self):
        self.assertEqual(self._run([0, 0])[0], 0)
        self.assertEqual(self._run([0, 1])[0], 1)
        self.assertEqual(self._run([0, -9])[0], 1)

    def test_binding_run_uses_fixed_shards_and_honors_disabled_deadline(self):
        result, processes, kwargs, stdout, stderr = self._run(
            [0], timeout=0,
        )
        self.assertEqual(result, 0)
        self.assertEqual(len(processes), self.gate.SHARD_COUNT)
        self.assertTrue(all(item["stdout"] is not subprocess.PIPE for item in kwargs))
        self.assertIn("ignored legacy", stdout)
        self.assertIn("10 shards, no wall-clock deadline", stdout)
        self.assertEqual(
            len({item["env"]["AGENTOS_STATE_ROOT"] for item in kwargs}),
            self.gate.SHARD_COUNT,
        )
        # Each shard's TMPDIR lives INSIDE its state sandbox: a SIGABRTed
        # shard never runs atexit, and ambient-TMPDIR leftovers (unprefixed
        # test state roots, git fixture templates) had accumulated 3.7 GB
        # by 2026-08-11. The driver's finally sweeps the sandbox instead.
        for item in kwargs:
            self.assertEqual(
                item["env"]["TMPDIR"],
                os.path.join(item["env"]["AGENTOS_STATE_ROOT"], "t"),
            )
            # sun_path budget: tests bind AF_UNIX sockets under their
            # TMPDIR and macOS caps the path at 104 bytes. Pin the
            # sandbox's OVERHEAD over the ambient temp base ("ag-XXXXXXXX/
            # s<N>/t" ≈ 17 chars), not the absolute length — this test
            # itself runs nested inside a gate shard's already-deep TMPDIR,
            # where an absolute pin red the gate (82 chars, 2026-08-11).
            overhead = (len(item["env"]["TMPDIR"])
                        - len(tempfile.gettempdir().rstrip(os.sep)))
            self.assertLess(overhead, 24)
        self.assertNotIn("OK", stdout)
        self.assertEqual(stderr, "")

    def test_red_prints_failed_shard_output_and_status(self):
        failed_output = "traceback detail\nRan 1 test in 0.001s\n\nFAILED\n"
        result, _, _, _, stderr = self._run(
            [0, 1], outputs=["green noise\n", failed_output],
        )
        self.assertEqual(result, 1)
        self.assertIn("traceback detail", stderr)
        self.assertIn("2:exit=1", stderr)
        self.assertIn("one or more shards failed", stderr)

    def test_incomplete_assignment_fails_closed(self):
        with mock.patch.object(self.gate, "partition_modules",
                               side_effect=RuntimeError("incomplete")):
            self.assertEqual(self.gate.run_gate(modules=["test_a"]), 1)

    def test_new_module_fails_before_launch_with_stable_diagnostic(self):
        lanes = (("test_a",),) + ((),) * 9
        popen = mock.Mock()
        stderr = io.StringIO()
        with mock.patch("sys.stderr", stderr):
            result = self.gate.run_gate(
                modules=["test_a", "test_new"], popen=popen, lane_map=lanes)
        self.assertEqual(result, 1)
        popen.assert_not_called()
        self.assertIn(
            "add discovered modules to the canonical lane map: test_new",
            stderr.getvalue())

    def test_red_shard_exit_never_terminates_running_siblings(self):
        # Complete-evidence rule: the first red is reported immediately but
        # siblings run to their own verdicts. The old first-red fail-fast
        # censored the red list (2026-08-06: a handoff said 3 regressions,
        # reality was 5; 2026-08-11: three wedge investigations each got
        # one shard's evidence).
        processes = [
            GateProcess(["green"], returncode=0),
            GateProcess(["red"], returncode=1),
            GateProcess(["alive"], hangs=True),
        ]
        with tempfile.TemporaryFile(mode="w+b") as output:
            output.write(b"progress\n")
            output.flush()
            stop = self.gate.threading.Event()
            stdout = io.StringIO()
            with mock.patch.object(
                    self.gate, "WATCHDOG_POLL_SECONDS", 0.001), \
                    mock.patch.object(
                        self.gate, "WATCHDOG_REPORT_SECONDS", 0.002), \
                    mock.patch("sys.stdout", stdout):
                thread = self.gate.threading.Thread(
                    target=self.gate._watch_shards,
                    args=(processes, [output], stop), daemon=True,
                )
                thread.start()
                try:
                    self.gate.time.sleep(0.01)
                    # The still-running sibling can reach its own verdict
                    # after the red was observed.
                    processes[2].returncode = 0
                    self.gate.time.sleep(0.005)
                finally:
                    stop.set()
                    thread.join(timeout=5)
                # A watchdog thread that outlives its test keeps the whole
                # gate shard alive after its verdict (2026-09-30 shard 6).
                self.assertFalse(thread.is_alive())
        self.assertIn("shard 2 exited 1", stdout.getvalue())
        self.assertIn(
            "siblings continue to their own verdicts", stdout.getvalue())
        self.assertNotIn("stopping remaining shards", stdout.getvalue())
        self.assertFalse(any(process.terminated for process in processes))

    def test_watchdog_observation_alone_never_terminates_work(self):
        processes = [
            GateProcess(["alive-a"], hangs=True),
            GateProcess(["alive-b"], hangs=True),
        ]
        with tempfile.TemporaryFile(mode="w+b") as output:
            output.write(b"progress\n")
            output.flush()
            stop = self.gate.threading.Event()
            stdout = io.StringIO()
            with mock.patch.object(
                    self.gate, "WATCHDOG_POLL_SECONDS", 0.001), \
                    mock.patch.object(
                        self.gate, "WATCHDOG_REPORT_SECONDS", 0.002), \
                    mock.patch("sys.stdout", stdout):
                thread = self.gate.threading.Thread(
                    target=self.gate._watch_shards,
                    args=(processes, [output], stop), daemon=True,
                )
                thread.start()
                try:
                    self.gate.time.sleep(0.01)
                finally:
                    stop.set()
                    thread.join(timeout=5)
                self.assertFalse(thread.is_alive())
        self.assertIn("verdict=unchanged", stdout.getvalue())
        self.assertFalse(any(process.terminated for process in processes))

    def test_legacy_timeout_and_load_values_cannot_change_verdict(self):
        with mock.patch.dict(os.environ, {
            "AGENTOS_GATE_TIMEOUT": "12.5",
            "AGENTOS_GATE_LOAD_SCALING": "1",
        }):
            self.assertEqual(self.gate.base_timeout(None), 0.0)
            self.assertTrue(self.gate.load_scaling_enabled())
        with mock.patch.dict(os.environ, {"AGENTOS_GATE_LOAD_SCALING": "0"}):
            self.assertFalse(self.gate.load_scaling_enabled())
        with mock.patch.object(self.gate.os, "getloadavg", return_value=(8.0, 0, 0)), \
                mock.patch.object(self.gate.os, "cpu_count", return_value=2):
            self.assertEqual(self.gate.load_scale_factor(), 4.0)
        with mock.patch.dict(os.environ, {"AGENTOS_GATE_LOAD_SCALING": "1"}), \
                mock.patch.object(self.gate, "load_scale_factor", return_value=2.0):
            self.assertEqual(self.gate.resolve_timeout(10.0), 0.0)


class LaneEnvContractPinTest(unittest.TestCase):
    """The copied-gate fallback is legal only while it stays byte-equal to
    the canonical contract it stands in for. tools/test_gate.py imports
    ``agentos.runner.verify.lane_pythonpath_entries`` and only falls back
    to its own ``_fallback_lane_pythonpath_entries`` when agentos is not
    importable alongside it -- the copied-gate mode
    test_copied_gate_does_not_infer_identity_from_test_name exercises, and
    real release environments that ship only tools/ and tests/ hit for
    real. If the two ever diverge, that fallback silently starts resolving
    lane imports differently than the gate it stands in for."""

    def test_fallback_matches_canonical_contract(self):
        from agentos.runner.verify import lane_pythonpath_entries
        gate = load_test_gate()
        for worktree in (ROOT, ROOT / "tests", Path("/tmp/some-worktree")):
            self.assertEqual(
                gate._fallback_lane_pythonpath_entries(worktree),
                lane_pythonpath_entries(worktree),
            )

    def test_gate_resolves_pythonpath_through_the_canonical_contract(self):
        gate = load_test_gate()
        from agentos.runner.verify import lane_pythonpath_entries
        self.assertEqual(
            gate.lane_pythonpath_entries(gate.ROOT),
            lane_pythonpath_entries(gate.ROOT),
        )


class NativeDrainStub:
    """A psycopg-free native store: the real drain SQL runs on SQLite.

    Only the dialect differs (JSON extraction and placeholders), so joins,
    workspace and project scoping, and the EXISTS/NOT EXISTS recovery
    contract are executed rather than re-implemented by the test.
    """

    KIND = "convert_from(n.payload,'UTF8')::jsonb->>'kind'"

    def __init__(self, path):
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(
            "CREATE TABLE missions(workspace_id TEXT,project_id TEXT,id TEXT,state TEXT,"
            "version INTEGER,run_id TEXT,blocked_reason TEXT,updated_at TEXT);"
            "CREATE TABLE graph_nodes(workspace_id TEXT,project_id TEXT,id TEXT,type TEXT,payload TEXT);"
            "CREATE TABLE graph_edges(workspace_id TEXT,project_id TEXT,src TEXT,dst TEXT,type TEXT,kind TEXT);")
        self.visible, self.fail_on, self.serial = True, None, 0

    def close(self):
        self.db.close()

    def execute(self, sql, params=()):
        if self.fail_on is not None and self.fail_on in sql:
            raise RuntimeError("native state unreadable")
        if "workspace_visibility_complete" in sql:
            rows = [{"complete": self.visible}]
        else:
            translated = sql.replace(self.KIND, "json_extract(n.payload,'$.kind')").replace("%s", "?")
            translated = re.sub(
                r"convert_from\(n\.payload,'UTF8'\)::jsonb(?:->>'(\w+)'|#>>'\{(\w+),(\w+)\}')",
                lambda match: "json_extract(n.payload,'$." + (match[1] or match[2] + "." + match[3]) + "')",
                translated)
            assert "::" not in translated and "convert_from" not in translated, translated
            rows = [dict(row) for row in self.db.execute(translated, list(params))]
            for row in rows:
                if "recovery_pending" in row:  # psycopg decodes EXISTS as bool
                    row["recovery_pending"] = bool(row["recovery_pending"])
        return SimpleNamespace(fetchall=lambda: rows, fetchone=lambda: rows[0] if rows else None)

    @property
    def transaction_active(self):
        return False

    def transaction(self, scope, **_kwargs):
        from contextlib import nullcontext
        return nullcontext(self)

    read_snapshot = transaction

    def mission(self, mission_id, state, *, project="p1", blocked=None):
        self.db.execute("INSERT INTO missions VALUES('w1',?,?,?,3,?,?,?)",
                        (project, mission_id, state, "run-" + mission_id, blocked, f"2026-10-08T00:00:{len(mission_id):02d}"))

    def node(self, node_type, payload, *, project="p1"):
        self.serial += 1
        node_id = f"{node_type.lower()}-{self.serial}"
        self.db.execute("INSERT INTO graph_nodes VALUES('w1',?,?,?,?)",
                        (project, node_id, node_type, json.dumps(payload)))
        return node_id

    def edge(self, src, dst, edge_type, *, project="p1", kind="asserted"):
        self.db.execute("INSERT INTO graph_edges VALUES('w1',?,?,?,?,?)", (project, src, dst, edge_type, kind))

    def decide(self, mission_id, *, kind="pipeline_recovery", project="p1"):
        decision = self.node("Decision", {"kind": kind, "options": ["resume", "defer", "abandon"]}, project=project)
        self.edge(decision, mission_id, "decides", project=project)
        return decision

    def answer(self, decision, choice="resume", *, project="p1"):
        self.edge(self.node("Answer", {"choice": choice}, project=project), decision, "answers", project=project)

    def resume(self, mission_id, decision, *, project="p1"):
        """What an owner resume commits: the Answer and a cleared advisory."""
        self.answer(decision, project=project)
        self.db.execute("UPDATE missions SET blocked_reason=NULL WHERE id=?", (mission_id,))

    def current(self, project, states):
        marks = ",".join("?" * len(states))
        return [{"mission_id": row["id"], "state": row["state"], "workflow_version": row["version"],
                 "run_id": row["run_id"], "blocked_reason": row["blocked_reason"],
                 "updated_at": row["updated_at"], "conversation_id": None, "decision_id": None}
                for row in self.db.execute(
                    f"SELECT * FROM missions WHERE project_id=? AND state IN ({marks}) "
                    "ORDER BY updated_at DESC,id DESC", [project, *states])]


def observe_gated_deploy(state):
    """One gated deploy cycle that must defer before stopping its owner."""

    class Gated(Deployer):
        def gate_candidate(self, candidate):
            return None

    repo = state / DEPLOY_CHECKOUT_NAME
    repo.mkdir()
    config = DeployConfig(repo, Path("/usr/bin/python3"), state)
    config.deployment_file.write_text(json.dumps({
        "schema": 1, "deployed_commit": "a" * 40, "checkout": str(repo),
        "source_repository": str(state / "source"), "git_common_dir": str(state / "common"),
        "remote": {"name": "origin", "url": "repo-url"}}))
    with mock.patch("agentos.deploy.os.getloadavg", return_value=(0.0, 0.0, 0.0)), \
            mock.patch("agentos.assurance_suite._git", side_effect=committed_assurance_git), \
            mock.patch.object(Deployer, "_candidate_gate_scope", return_value={
                "kind": "focused", "reason": "fixture", "base_commit": "a" * 40, "modules": []}), \
            mock.patch("agentos.release_checks.environment_identity", return_value="test-environment"), \
            mock.patch("agentos.deploy.VERIFYING_REVIEWING_DRAIN_TIMEOUT_SECONDS", -1.0):
        deployer = Gated(config, sleep=lambda _: None)
        checkouts = iter(["old", "old"])
        deployer.validate_checkout = lambda: next(checkouts)
        deployer.fetch_candidate = lambda: "new"
        deployer.active_planning_jobs = lambda: 0
        deployer.stop_owner = mock.Mock(side_effect=AssertionError("a live pipeline keeps its owner"))
        result = deployer.observe()
    deployer.stop_owner.assert_not_called()
    result.pop("deployment_timing")
    return result


def transition_at(timestamp):
    """A workflow.transition `at` stamp, in the format agentos.ids.utc_now writes."""
    from datetime import datetime, timezone
    return datetime.fromtimestamp(timestamp, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


class ParkedPipelineDrainTests(unittest.TestCase):
    """#1168: restart-parked pipelines await their owner, not a deploy."""

    HEARTBEAT_AT = 1_000_000.0

    def setUp(self):
        self.enterContext(mock.patch.object(Deployer, "port_owner", return_value=4242))
        patch_ample_disk(self)
        from agentos.storage.pipeline_choices import PAUSED, REQUESTED
        self.requested, self.paused = REQUESTED, PAUSED
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.state = Path(temp.name).resolve() / "state"
        self.state.mkdir()
        self.store = NativeDrainStub(Path(temp.name) / "native.sqlite3")
        self.addCleanup(self.store.close)
        self.clock = FakeClock()
        # Any psycopg import below would fail: the stub is the only store.
        self.enterContext(mock.patch.dict(sys.modules, {"psycopg": None}))
        self.enterContext(mock.patch.dict(os.environ, {"AGENTOS_POSTGRES_CONFIG": str(self.state / "postgres.json")}))
        self.enterContext(mock.patch("agentos.storage.deploy_state.open_graph", lambda root, **_: SimpleNamespace(
            database=self.store, scope=SimpleNamespace(workspace="w1"), close=lambda: None)))
        self.enterContext(mock.patch("agentos.deploy.time", SimpleNamespace(
            monotonic=self.clock.monotonic, sleep=lambda seconds: self.clock.sleep(seconds),
            time=lambda: self.HEARTBEAT_AT)))
        from agentos.worker import read_heartbeat
        self.enterContext(mock.patch("agentos.deploy.worker_mod.read_heartbeat",
                                     lambda root: read_heartbeat(root, now=self.HEARTBEAT_AT + 1)))

    def seed(self):
        """Live, parked, and near-miss pipelines across two projects."""
        store = self.store
        store.mission("m-live", "VERIFYING")
        store.mission("m-decision", "REVIEWING")
        self.pending = store.decide("m-decision")
        store.mission("m-blocked", "VERIFYING", blocked=self.requested)
        store.mission("m-answered", "VERIFYING")
        store.answer(store.decide("m-answered"))
        store.mission("m-unrelated", "REVIEWING")
        store.decide("m-unrelated", kind="delivery_recovery")
        store.decide("m-live-elsewhere")  # a pending card for another mission
        store.mission("m-paused", "REVIEWING", blocked=self.paused)
        store.mission("m-near-miss", "VERIFYING", blocked=self.requested + " (stale copy)")
        store.mission("m-running", "RUNNING", blocked=self.requested)
        store.mission("q-live", "REVIEWING", project="p2")
        store.mission("q-parked", "VERIFYING", project="p2")
        store.decide("q-parked", project="p2")

    def heartbeat(self, mission_ids):
        from agentos.worker import write_heartbeat
        write_heartbeat(self.state, canaries_ready=True, verifying_reviewing=mission_ids, now=self.HEARTBEAT_AT)

    def drain(self, timeout_seconds=0.0):
        from agentos.deploy import await_verifying_reviewing_drain
        return await_verifying_reviewing_drain(self.state, timeout_seconds=timeout_seconds, poll_interval_seconds=1.0)

    def worker_service(self, project):
        from agentos.service import MissionService
        from agentos.storage.project_graph import ProjectGraph
        service = MissionService.__new__(MissionService)
        service.graph = ProjectGraph(self.store, SimpleNamespace(workspace="w1"), project)
        return service

    def pipeline_ids(self, service):
        from agentos.storage.worker_projects import pipeline_rows
        return sorted(row["mission_id"] for row in pipeline_rows(service))

    def native_rows(self):
        store = self.store
        return mock.patch("agentos.storage.mission_rows.PostgresMissionRows.all_current",
                          lambda rows, *, states=None, repository_root=None: store.current(rows.project, states))

    def test_pipeline_rows_publish_only_live_pipelines_and_keep_row_shape(self):
        self.seed()
        service = self.worker_service("p1")
        with self.native_rows():
            from agentos.storage.worker_projects import pipeline_rows
            rows = pipeline_rows(service)
        self.assertEqual(sorted(row["mission_id"] for row in rows),
                         ["m-answered", "m-live", "m-near-miss", "m-paused", "m-unrelated"])
        self.assertEqual(rows, [row for row in self.store.current("p1", ("VERIFYING", "REVIEWING"))
                                if row["mission_id"] in {r["mission_id"] for r in rows}])
        with self.native_rows():
            self.assertEqual(self.pipeline_ids(self.worker_service("p2")), ["q-live"])

    def test_pipeline_rows_count_a_resumed_mission_on_the_next_observation(self):
        self.seed()
        service = self.worker_service("p1")
        with self.native_rows():
            before = self.pipeline_ids(service)
            self.store.resume("m-decision", self.pending)
            self.store.resume("m-blocked", self.store.decide("m-blocked"))
            after = self.pipeline_ids(service)
        self.assertNotIn("m-decision", before)
        self.assertNotIn("m-blocked", before)
        self.assertEqual(sorted(set(after) - set(before)), ["m-blocked", "m-decision"])

    def test_workspace_drain_reader_matches_the_worker_classification(self):
        from agentos.storage.deploy_state import draining
        self.seed()
        observed = draining(self.state)
        self.assertEqual(sorted(observed["parked"]), ["m-blocked", "m-decision", "q-parked"])
        self.assertEqual(sorted(observed["live"]),
                         ["m-answered", "m-live", "m-near-miss", "m-paused", "m-unrelated", "q-live"])
        with self.native_rows():
            worker_live = self.pipeline_ids(self.worker_service("p1")) + self.pipeline_ids(self.worker_service("p2"))
        self.assertEqual(sorted(worker_live), sorted(observed["live"]))

    def test_parked_pipelines_listed_by_an_older_heartbeat_do_not_block(self):
        self.store.mission("m-decision", "REVIEWING")
        self.store.decide("m-decision")
        self.store.mission("m-blocked", "VERIFYING", blocked=self.requested)
        self.heartbeat(["m-blocked", "m-decision"])
        self.assertEqual(self.drain(timeout_seconds=30.0), {"drained": True, "mission_ids": []})
        self.assertEqual(self.clock.sleeps, 0)

    def test_live_pipeline_blocks_alongside_parked_ones(self):
        self.seed()
        self.heartbeat(["m-blocked", "m-decision", "m-live", "m-heartbeat-only"])
        result = self.drain(timeout_seconds=3.0)
        self.assertFalse(result["drained"])
        self.assertEqual(result["mission_ids"], ["m-answered", "m-heartbeat-only", "m-live", "m-near-miss",
                                                 "m-paused", "m-unrelated", "q-live"])
        self.assertEqual(self.clock.now, 3.0)

    def test_resumed_pipeline_counts_as_live_on_the_next_observation(self):
        self.store.mission("m-live", "VERIFYING")
        self.store.mission("m-parked", "REVIEWING", blocked=self.requested)
        decision = self.store.decide("m-parked")
        self.heartbeat(["m-live", "m-parked"])
        observations = []
        def advance(seconds):
            observations.append(self.clock.now)
            FakeClock.sleep(self.clock, seconds)
            if len(observations) == 1:
                self.store.db.execute("UPDATE missions SET state='DONE' WHERE id='m-live'")
                self.store.resume("m-parked", decision)
                self.heartbeat(["m-parked"])
        self.clock.sleep = advance
        self.assertEqual(self.drain(timeout_seconds=2.0), {"drained": False, "mission_ids": ["m-parked"]})
        self.assertEqual(observations, [0.0, 1.0])

    def verifying(self, mission_id, *started_ago, budget=None):
        """A VERIFYING mission whose verification (re)started `started_ago` seconds back."""
        self.store.mission(mission_id, "VERIFYING")
        limits = {} if budget is None else {"limits": {"timeout_seconds": budget}}
        self.store.db.execute("INSERT INTO graph_nodes VALUES('w1','p1',?,'Mission',?)",
                              (mission_id, json.dumps({"goal": mission_id, **limits})))
        for seconds in started_ago:
            event = self.store.node("Event", {"kind": "workflow.transition", "mission": mission_id,
                                              "state": "VERIFYING", "at": transition_at(self.HEARTBEAT_AT - seconds)})
            self.store.edge(mission_id, event, "produced")

    def test_overrun_verification_stops_holding_activation_and_is_reported(self):
        from agentos.deploy import drain_deferral
        self.verifying("m-overrun", 9_600, budget=5400)
        self.verifying("m-default-budget", 3_700)
        # A retry restarted verification 600s ago: only the latest start counts.
        self.verifying("m-in-budget", 99_000, 600, budget=5400)
        self.heartbeat(["m-overrun", "m-default-budget", "m-in-budget"])
        with mock.patch("os.kill", side_effect=AssertionError("nothing is killed")), \
                mock.patch("os.killpg", side_effect=AssertionError("nothing is killed")):
            result = self.drain(timeout_seconds=2.0)
            self.assertEqual(result, {"drained": False, "mission_ids": ["m-in-budget"],
                                      "overrun": ["m-default-budget", "m-overrun"]})
            self.assertEqual(drain_deferral(result, "c" * 40)["awaited"], [
                {"mission_id": "m-in-budget", "classification": "live"},
                {"mission_id": "m-default-budget", "classification": "overrun"},
                {"mission_id": "m-overrun", "classification": "overrun"}])
            self.store.db.execute("UPDATE missions SET state='DONE' WHERE id='m-in-budget'")
            self.heartbeat(["m-overrun", "m-default-budget"])
            self.clock.sleeps = 0
            self.assertEqual(self.drain(timeout_seconds=30.0), {
                "drained": True, "mission_ids": [], "overrun": ["m-default-budget", "m-overrun"]})
        self.assertEqual(self.clock.sleeps, 0)

    def test_unreadable_native_state_defers_with_an_explicit_marker(self):
        from agentos.deploy import DRAIN_UNREADABLE, drain_deferral
        from agentos.storage.worker_projects import RECOVERY_PENDING
        self.seed()
        self.heartbeat(["m-blocked", "m-decision"])
        for failure in ("fail_on", "visible"):
            with self.subTest(failure=failure):
                if failure == "fail_on":
                    self.store.fail_on = RECOVERY_PENDING
                else:
                    self.store.fail_on, self.store.visible = None, False
                result = self.drain()
                self.assertEqual(result, {"drained": False,
                                          "mission_ids": ["m-blocked", "m-decision", DRAIN_UNREADABLE]})
                self.assertEqual(drain_deferral(result, "c" * 40)["awaited"], [
                    {"mission_id": "m-blocked", "classification": "live"},
                    {"mission_id": "m-decision", "classification": "live"},
                    {"mission_id": DRAIN_UNREADABLE, "classification": "unreadable"}])

    def test_deferral_names_each_live_blocker_and_omits_parked_ones(self):
        self.seed()
        self.heartbeat(["m-blocked", "m-decision", "m-live"])
        self.store.db.execute("DELETE FROM missions WHERE id NOT IN ('m-live','m-blocked','m-decision','q-parked')")
        result = observe_gated_deploy(self.state)
        self.assertEqual(result, {
            "status": "deferred", "reason": "verifying_reviewing_active", "commit": "new",
            "mission_ids": ["m-live"], "awaited": [{"mission_id": "m-live", "classification": "live"}]})
        self.assertNotIn("m-blocked", json.dumps(result))
        self.assertNotIn("m-decision", json.dumps(result))


class NativeDeployStateTests(NativeCase):
    """The deploy driver's planning, drain and receipt reads on PostgreSQL.

    The state root carries a real postgres.json, so each read opens the
    database the way the core's driver does.
    """

    def setUp(self):
        super().setUp()
        self.addCleanup(refuse_sqlite_graph())
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.state = Path(temp.name).resolve() / "state"
        self.state.mkdir(mode=0o700)
        repo = self.state / DEPLOY_CHECKOUT_NAME
        repo.mkdir()
        self.config = DeployConfig(repo, Path("/usr/bin/python3"), self.state)
        self.dsn_file = self.state / "runtime.dsn"
        self.dsn_file.write_text(self.runtime_dsn)
        self.dsn_file.chmod(0o600)
        host = self.identities.host(self.scope.workspace, "deploy state fixture")
        config = self.state / "postgres.json"
        config.write_text(json.dumps({
            "version": 1, "workspace": str(self.scope.workspace), "principal": str(self.scope.principal),
            "project": str(self.project), "host": str(host), "dsn_file": str(self.dsn_file),
            "blobs_dir": str(self.state / "blobs")}))
        config.chmod(0o600)
        self.enterContext(mock.patch.dict(os.environ, {"AGENTOS_POSTGRES_CONFIG": str(config)}))
        from agentos.storage.blobs import BlobStore
        from agentos.storage.jobs import JobStore
        self.jobs = JobStore(self.database, BlobStore(self.state / "blobs"))

    def make_unreadable(self):
        """The driver can no longer open native state: its DSN file is gone."""
        self.dsn_file.unlink()

    def job(self, job_id, *, claim=False):
        self.jobs.accept(self.scope, self.project, job_id=job_id, kind="plan", request={})
        if claim:
            return self.jobs.claim(self.scope, self.project, job_id, expected_version=0)
        return None

    def test_planning_registry_defers_and_unreadable_fails_closed(self):
        self.job("job-queued")
        self.assertEqual(Deployer(self.config).active_planning_jobs(), 1)
        self.make_unreadable()
        with self.assertRaisesRegex(DeployError, "unreadable"):
            Deployer(self.config).active_planning_jobs()
        with self.assertRaisesRegex(DeployError, "unreadable"):
            Deployer(self.config).planning_job_detail()

    def test_planning_deferral_is_unbounded_and_names_the_deferring_jobs(self):
        """Unbounded, active planning jobs defer deploys until they clear —
        the 2026-07-30 deadlock (a wedged serve held jobs "running" and the
        deferral blocked the deploy/respawn that would reconcile them) is
        recovered by hand via reconcile(), not by a starvation clock."""
        self.job("job-wedged", claim=True)
        self.admin.execute(
            "UPDATE agentos.jobs SET accepted_at=accepted_at-interval '1 hour' "
            "WHERE workspace_id=%s AND id=%s", (self.scope.workspace, "job-wedged"))
        deployer = Deployer(self.config)
        self.assertEqual(deployer.active_planning_jobs(), 1)
        detail = deployer.planning_job_detail()
        self.assertEqual(detail[0]["job_id"], "job-wedged")
        self.assertEqual(detail[0]["status"], "running")
        self.assertGreater(detail[0]["age_seconds"], 0)

    def test_planning_deferral_uses_only_the_current_attempt(self):
        """A retried job defers by its current attempt; the failed attempt
        before it never does."""
        claim = self.job("selected", claim=True)
        deployer = Deployer(self.config)
        self.assertEqual(deployer.active_planning_jobs(), 1)
        self.assertEqual(deployer.planning_job_detail()[0]["status"], "running")
        self.jobs.finish(self.scope, self.project, "selected", claim["token"], error_code="fixture_failed")
        self.assertEqual(deployer.active_planning_jobs(), 0)
        self.assertEqual(deployer.planning_job_detail(), [])
        self.jobs.retry(self.scope, self.project, "selected", expected_version=claim["version"] + 1,
                        reason="fixture retry")
        self.assertEqual(deployer.active_planning_jobs(), 1)
        self.assertEqual(deployer.planning_job_detail()[0]["status"], "queued")
        retried = self.jobs.claim(self.scope, self.project, "selected", expected_version=claim["version"] + 2)
        self.jobs.finish(self.scope, self.project, "selected", retried["token"], result={"ok": True})
        self.assertEqual(deployer.active_planning_jobs(), 0)
        self.assertEqual(deployer.planning_job_detail(), [])

    def test_drain_reports_in_flight_missions_until_the_heartbeat_clears(self):
        """await_verifying_reviewing_drain returns immediately once the
        worker heartbeat's verifying_reviewing list is empty (including the
        absent-heartbeat case), polls and reports the in-flight mission_ids
        while it isn't, and never fabricates a drained result once the
        bounded window elapses with work still in flight. A REVIEWING mission
        in the database still holds the drain after the heartbeat clears."""
        from agentos.deploy import await_verifying_reviewing_drain
        from agentos.worker import write_heartbeat

        no_heartbeat = await_verifying_reviewing_drain(
            self.state, timeout_seconds=5.0)
        self.assertEqual(
            no_heartbeat, {"drained": True, "mission_ids": []})

        write_heartbeat(
            self.state, canaries_ready=True,
            verifying_reviewing=["m-verifying"], now=time.time())
        undrained = await_verifying_reviewing_drain(
            self.state, timeout_seconds=0.3, poll_interval_seconds=0.05)
        self.assertEqual(undrained,
                         {"drained": False, "mission_ids": ["m-verifying"]})

        write_heartbeat(
            self.state, canaries_ready=True, verifying_reviewing=[],
            now=time.time())
        drained = await_verifying_reviewing_drain(
            self.state, timeout_seconds=2.0, poll_interval_seconds=0.05)
        self.assertEqual(drained, {"drained": True, "mission_ids": []})

        self.mission("m-durable-review")
        self.advance("m-durable-review", ("APPROVED", "approve"), ("RUNNING", "launch"),
                     ("VERIFYING", "verify_begin"), ("REVIEWING", "review_begin"))
        durable = await_verifying_reviewing_drain(
            self.state, timeout_seconds=0.0)
        self.assertEqual(
            durable,
            {"drained": False, "mission_ids": ["m-durable-review"]})

    def _put_mission_run(self, mission_id):
        mission = self.mission(mission_id)
        run = self.graph.put_node(
            "Run", {"engine": "codex"},
            {"creator": "agentos", "mission": mission.id})
        self.graph.put_edge(mission.id, run.id, "executed_as")
        return mission, run

    def _deploy_receipts(self):
        return [node for node in self.graph.nodes_of_type("Receipt", limit=1000)
                if node.payload.get("effect") == "deploy"]

    def test_record_deploy_receipts_attributes_missions_and_is_idempotent(self):
        """A fake deployed range with two mission merges yields exactly two
        deploy Receipts binding effect/run/mission/deployed+candidate sha/
        health facts; re-running the same cycle appends none of them again;
        a commit with no delivery record is skipped and noted, never
        fatal."""
        previous = "0" * 40
        candidate = "3" * 40
        commit_a = "1" * 40
        commit_b = "2" * 40
        unattributable = "4" * 40

        mission_a, run_a = self._put_mission_run("mission-a")
        mission_b, run_b = self._put_mission_run("mission-b")
        for run, sha in ((run_a, commit_a), (run_b, commit_b)):
            self.graph.put_node(
                "Receipt", {"effect": "merge", "run": run.id, "sha": sha},
                {"creator": "agentos"})

        health = {"commit": candidate, "policy_digest": "sha256:" + "d" * 64}
        deployer = Deployer(self.config)
        deployer._output = mock.Mock(
            return_value=f"{commit_a}\n{commit_b}\n{unattributable}")
        result = deployer.record_deploy_receipts(previous, candidate, health)

        self.assertEqual(len(result["recorded"]), 2)
        self.assertEqual(
            {row["mission"] for row in result["recorded"]},
            {mission_a.id, mission_b.id})
        self.assertEqual(len(result["skipped"]), 1)
        self.assertEqual(result["skipped"][0]["commit"], unattributable)
        self.assertEqual(
            result["skipped"][0]["reason"], "no_delivery_record")

        deploy_receipts = self._deploy_receipts()
        self.assertEqual(len(deploy_receipts), 2)
        by_run = {node.payload["run"]: node for node in deploy_receipts}
        self.assertEqual(set(by_run), {run_a.id, run_b.id})
        for run, mission, commit in (
                (run_a, mission_a, commit_a), (run_b, mission_b, commit_b)):
            receipt = by_run[run.id]
            self.assertEqual(receipt.payload["effect"], "deploy")
            self.assertEqual(receipt.payload["deployed_commit"], candidate)
            self.assertEqual(receipt.payload["candidate_sha"], candidate)
            self.assertEqual(receipt.payload["merge_commit"], commit)
            self.assertEqual(receipt.payload["health"], health)
            self.assertEqual(receipt.provenance["mission"], mission.id)
            neighbors = self.graph.neighbors(
                receipt.id, edge_type="receipt_of", direction="out")
            self.assertEqual(
                [node.id for _, node in neighbors], [mission.id])

        deployer_rerun = Deployer(self.config)
        deployer_rerun._output = mock.Mock(
            return_value=f"{commit_a}\n{commit_b}\n{unattributable}")
        rerun = deployer_rerun.record_deploy_receipts(
            previous, candidate, health)
        self.assertEqual(rerun["recorded"], [])
        self.assertEqual(len(rerun["skipped"]), 1)
        self.assertEqual(len(self._deploy_receipts()), 2)

    def test_record_deploy_receipts_never_fails_the_deploy(self):
        """An unreadable graph or a broken range must not raise: the deploy
        already succeeded, so attribution failure is recorded, not fatal."""
        deployer = Deployer(self.config)
        deployer._output = mock.Mock(side_effect=DeployError("git boom"))
        result = deployer.record_deploy_receipts(
            "0" * 40, "1" * 40, {"commit": "1" * 40})
        self.assertEqual(result["recorded"], [])
        self.assertEqual(len(result["skipped"]), 1)
        self.assertIsNone(result["skipped"][0]["commit"])

        self.make_unreadable()
        deployer2 = Deployer(self.config)
        deployer2._output = mock.Mock(return_value="1" * 40)
        result2 = deployer2.record_deploy_receipts(
            "0" * 40, "2" * 40, {"commit": "2" * 40})
        self.assertEqual(result2["recorded"], [])
        self.assertEqual(len(result2["skipped"]), 1)


if __name__ == "__main__":
    unittest.main()
