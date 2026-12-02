"""The core release rebuilds and repins its Fly worker image (flag on).

Fail-less plan 2026-10-30, D3. Disposable state roots, fake flyctl, fake
Machines API and a stubbed canary only; no Fly, registry, git remote or
production state.
"""

import hashlib
import json
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from agentos import core_release, worker_release
from agentos.deploy import DeployError
from agentos.runner import linux_sandbox
from agentos.runner.host_lease import HostLease
from agentos.runner.remote import load_hosts
from agentos.runner.worker_contract import worker_findings

ROOT = Path(__file__).resolve().parents[1]
SANDBOX = "agentos/runner/linux_sandbox.py"
REPOSITORY = "registry.fly.io/agentos-exec-claude"
OLD, CANDIDATE, DEPLOYED = "0123456789ab", "c" * 40, "d" * 40


def image(label, fill):
    return f"{REPOSITORY}:worker-{label}@sha256:" + fill * 64


PINNED, BUILT, REBUILT = image(OLD, "a"), image(CANDIDATE[:12], "b"), image(CANDIDATE[:12], "e")


def entry(name, app, engine, machine):
    return {"name": name, "kind": "fly", "repository_path": "/data/agentos/repository",
            "engines": [engine], "engine_slots": {engine: 1}, "os": "linux",
            "architecture": "x86_64", "version": "6.1", "capabilities": [],
            "fly": {"app": app, "machine": machine, "volume": "vol_" + machine, "region": "lax",
                    "image": PINNED, "size": {"cpu_kind": "shared", "cpus": 4, "memory_mb": 8192}}}


def row(machine, pinned, state="stopped"):
    return {"id": machine, "state": state, "config": {"image": pinned, "env": {"AGENTOS_EXEC_ENGINE": "x"}},
            "image_ref": {"digest": pinned.rsplit("@", 1)[1]}}


class FakeMachines:
    """Machines API for the worker apps: read and update one Machine."""

    def __init__(self):
        self.rows = {"m1claude": row("m1claude", PINNED), "m2codex": row("m2codex", PINNED)}
        self.updates = []

    def call(self, method, path, payload=None, *, allowed_statuses=frozenset()):
        current = self.rows[path.split("/")[2]]
        if method == "POST":
            self.updates.append((current["id"], payload))
            pinned = payload["config"]["image"]
            current["config"] = payload["config"]
            current["image_ref"] = {"digest": pinned.rsplit("@", 1)[1]}
        return json.loads(json.dumps(current))


class FakeReleaser:
    def __init__(self, state_root, *, builds, smokes=(), deployed_sources=None):
        self.config = SimpleNamespace(state_root=state_root)
        self._http = None
        self.data = {}
        self.builds, self.outputs = [], list(builds)
        self.smokes, self.smoke_outcomes = [], list(smokes)
        self.api = FakeMachines()
        self.clock = 0.0
        self.sources = {OLD: {SANDBOX: (ROOT / SANDBOX).read_text(encoding="utf-8").replace(
                            "def placement_drill(", "def _renamed_drill(")},
                        DEPLOYED: deployed_sources or {},
                        # The stage is a worktree of the candidate, so the
                        # deploy checkout holds the commit a new tag names.
                        CANDIDATE: {},
                        CANDIDATE[:12]: {}}

    def _attestation(self):
        return json.loads(json.dumps(self.data))

    def _write_attestation(self, data):
        self.data = json.loads(json.dumps(data))

    def _source_at(self, commit, path):
        if commit not in self.sources:
            raise LookupError(commit)
        text = self.sources[commit].get(path)
        return text if text is not None else (ROOT / path).read_text(encoding="utf-8")

    def _flyctl_env(self, token):
        return {"FLY_API_TOKEN": token}

    def _run(self, argv, **kwargs):
        self.builds.append(argv)
        code, output = self.outputs.pop(0)
        return subprocess.CompletedProcess(argv, code, output, "")

    def _smoke_image(self, token, candidate, pinned, digest, spec):
        self.smokes.append((pinned, spec.label))
        outcome = self.smoke_outcomes.pop(0) if self.smoke_outcomes else None
        if outcome is not None:
            raise outcome
        return digest, pinned

    def _machines_api(self, app, token):
        return self.api

    def _monotonic(self):
        return self.clock

    def _sleep(self, seconds):
        self.clock += seconds


def pushed(pinned):
    return 0, f"--> Pushing image done\nimage: {pinned}\n"


class WorkerReleaseTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="agentos-worker-release-")
        self.addCleanup(directory.cleanup)
        self.state = Path(directory.name)
        (self.state / "policy.json").write_text(json.dumps({worker_release.POLICY_KEY: True}))
        self.enterContext(mock.patch.dict("os.environ", {worker_release.CHECK_IMAGE_ENV: PINNED}))
        (self.state / "hosts.json").write_text(json.dumps({"hosts": [
            entry("fly-claude", "agentos-exec-claude", "claude", "m1claude"),
            entry("fly-codex", "agentos-exec-codex", "codex", "m2codex")]}))
        self.proved = []
        self.enterContext(mock.patch.object(worker_release, "_prove",
                                             side_effect=lambda releaser, name, token: self.proved.append(name)))

    def releaser(self, **kwargs):
        return FakeReleaser(self.state, **kwargs)

    def refresh(self, releaser):
        hosts = load_hosts(self.state)
        findings = worker_findings(ROOT, hosts, releaser._source_at)
        return worker_release.refresh(releaser, ROOT, hosts, findings, candidate=CANDIDATE,
                                      deployed=DEPLOYED, token="token")

    def pins(self):
        return {host.name: host.fly.image for host in load_hosts(self.state)}

    def test_a_stale_image_is_rebuilt_smoked_and_repinned_canary_first(self):
        releaser = self.releaser(builds=[pushed(BUILT)])
        self.assertIsNone(self.refresh(releaser))
        self.assertEqual(self.pins(), {"fly-claude": BUILT, "fly-codex": BUILT})
        argv = releaser.builds[0]
        self.assertEqual(argv[:4], ["flyctl", "deploy", "--app", "agentos-exec-claude"])
        self.assertIn("worker-" + CANDIDATE[:12], argv)
        self.assertEqual(releaser.smokes, [(BUILT, "worker")])
        self.assertEqual(self.proved, ["fly-claude"], "one canary, before the other host moves")
        self.assertTrue(all(update["skip_launch"] for _, update in releaser.api.updates))
        self.assertEqual(releaser.api.updates[0][1]["config"]["env"], {"AGENTOS_EXEC_ENGINE": "x"},
                         "only the image changes")
        moved = releaser.data[worker_release.PINS_KEY][-1]["moved"]
        self.assertEqual([(item["host"], item["previous"]) for item in moved],
                         [("fly-claude", PINNED), ("fly-codex", PINNED)])
        self.assertEqual(worker_findings(ROOT, load_hosts(self.state), releaser._source_at), [])

    def test_a_current_image_needs_no_build(self):
        releaser = self.releaser(builds=[])
        releaser.sources[OLD] = {}
        with mock.patch.object(worker_release, "_built") as built, \
                mock.patch("agentos.runner.worker_contract.drift", return_value=[]):
            self.assertIsNone(self.refresh(releaser))
        built.assert_not_called()
        self.assertEqual(worker_release.check_cell_env(releaser, CANDIDATE), {})

    def test_registry_lag_gets_one_re_push(self):
        releaser = self.releaser(builds=[pushed(BUILT), pushed(REBUILT)],
                                 # Looked up now: another lane may reload core_release.
                                 smokes=[core_release.ImageUnresolvable("worker image unresolvable")])
        self.assertIsNone(self.refresh(releaser))
        self.assertEqual(len(releaser.builds), 2)
        self.assertEqual(set(self.pins().values()), {REBUILT})

    def test_a_failed_build_defers_then_parks_with_the_guard_refusal(self):
        failing = [(1, "error: builder unavailable")] * worker_release.BUILD_PARK_AFTER
        releaser = self.releaser(builds=failing)
        for count in range(1, worker_release.BUILD_PARK_AFTER):
            waiting = self.refresh(releaser)
            self.assertEqual((waiting["reason"], waiting["failures"]), ("worker_image_failed", count))
        with self.assertRaisesRegex(DeployError, "worker image refused: .*placement_drill"):
            self.refresh(releaser)
        self.assertEqual(self.pins(), {"fly-claude": PINNED, "fly-codex": PINNED})

    def test_drift_alone_never_holds_the_core(self):
        releaser = self.releaser(builds=[(1, "error: builder unavailable")])
        releaser.sources[OLD] = {}
        with mock.patch("agentos.runner.worker_contract.drift", return_value=["worker-x predates changes"]):
            self.assertIsNone(self.refresh(releaser))
        self.assertEqual(releaser.data[worker_release.FAILURES_KEY]["count"], 1)

    def verifier_releaser(self, **kwargs):
        releaser = self.releaser(**kwargs)
        verifier = "agentos/runner/verify.py"
        releaser.sources[OLD] = {verifier: (ROOT / verifier).read_text() + "\n# older verifier\n"}
        return releaser

    def test_changed_verifier_selects_smoked_candidate_despite_a_busy_host(self):
        releaser = self.verifier_releaser(builds=[pushed(BUILT)])
        busy = HostLease(self.state, "fly-codex")
        self.assertTrue(busy.acquire(0.0))
        try:
            self.assertIsNone(self.refresh(releaser))
            self.assertEqual(worker_release.check_cell_env(releaser, CANDIDATE),
                             {worker_release.CHECK_IMAGE_ENV: BUILT})
            self.assertEqual(self.pins(), {"fly-claude": BUILT, "fly-codex": PINNED})
        finally:
            busy.release()
        self.assertEqual(releaser.smokes, [(BUILT, "worker")])
        self.assertNotIn(worker_release.HOLD_KEY, releaser.data)

    def test_check_dependency_drift_alone_builds_even_when_hosts_are_current(self):
        releaser = self.releaser(builds=[pushed(BUILT)])
        dependency = "agentos/ids.py"
        releaser.sources[OLD] = {dependency: (ROOT / dependency).read_text() + "\n# older dependency\n"}
        hosts_file = self.state / "hosts.json"
        hosts_file.write_text(hosts_file.read_text().replace(PINNED, BUILT))
        self.assertIsNone(self.refresh(releaser))
        self.assertEqual(releaser.smokes, [(BUILT, "worker")])
        self.assertEqual(releaser.api.updates, [])
        self.assertEqual(worker_release.check_cell_env(releaser, CANDIDATE),
                         {worker_release.CHECK_IMAGE_ENV: BUILT})

    def test_required_check_build_or_smoke_failure_defers_without_a_stale_release(self):
        for builds, smokes in (([(1, "builder unavailable")], []),
                               ([pushed(BUILT)], [DeployError("worker import failed")])):
            with self.subTest(smokes=bool(smokes)):
                releaser = self.verifier_releaser(builds=builds, smokes=smokes)
                for _ in range(2):
                    if not releaser.outputs:
                        releaser.outputs = [(1, "builder unavailable")]
                    waiting = self.refresh(releaser)
                    self.assertEqual((waiting["status"], waiting["reason"]),
                                     ("deferred", "check_image_update_failed"))
                self.assertNotIn(worker_release.BUILD_KEY, releaser.data)
                self.assertEqual(set(self.pins().values()), {PINNED})
                with self.assertRaises(worker_release.WorkerImageFailed):
                    worker_release.check_cell_env(releaser, CANDIDATE)

    def test_host_repin_failure_does_not_discard_a_successful_check_build(self):
        releaser = self.verifier_releaser(builds=[pushed(BUILT)])
        with mock.patch.object(worker_release, "repin", side_effect=OSError("disk full")):
            self.assertIsNone(self.refresh(releaser))
        self.assertEqual(set(self.pins().values()), {PINNED})
        self.assertEqual(worker_release.check_cell_env(releaser, CANDIDATE),
                         {worker_release.CHECK_IMAGE_ENV: BUILT})

    def test_worker_build_keeps_the_digest_that_passed_smoke(self):
        releaser = self.verifier_releaser(builds=[pushed(BUILT)])
        with mock.patch.object(releaser, "_smoke_image", return_value=(REBUILT.rsplit("@", 1)[1], REBUILT)):
            self.assertIsNone(self.refresh(releaser))
        self.assertEqual(worker_release.check_cell_env(releaser, CANDIDATE),
                         {worker_release.CHECK_IMAGE_ENV: REBUILT})

    def test_a_deployed_core_the_new_image_cannot_serve_is_refused_before_building(self):
        deployed = (ROOT / SANDBOX).read_text(encoding="utf-8") + (
            '\n_LEGACY = "from agentos.runner.linux_sandbox import vanished_helper\\n"\n')
        releaser = self.releaser(builds=[], deployed_sources={SANDBOX: deployed})
        waiting = self.refresh(releaser)
        self.assertEqual(waiting["reason"], "worker_image_failed")
        self.assertIn("vanished_helper", waiting["detail"])
        self.assertEqual(releaser.builds, [])

    def test_a_busy_host_keeps_its_pin_and_the_release_waits_bounded(self):
        releaser = self.releaser(builds=[pushed(BUILT)])
        busy = HostLease(self.state, "fly-codex")
        self.assertTrue(busy.acquire(0.0))
        try:
            waiting = self.refresh(releaser)
        finally:
            busy.release()
        self.assertEqual((waiting["reason"], waiting["moved"]), ("worker_hosts_busy", ["fly-claude"]))
        self.assertEqual(self.pins(), {"fly-claude": BUILT, "fly-codex": PINNED})
        self.assertIsNone(self.refresh(releaser), "the next tick reuses the image")
        self.assertEqual((len(releaser.builds), self.proved), (1, ["fly-claude"]))
        self.assertEqual(self.pins()["fly-codex"], BUILT)

    def test_a_hold_past_its_cap_parks(self):
        releaser = self.releaser(builds=[pushed(BUILT)])
        releaser.api.rows["m2codex"]["state"] = "started"
        with mock.patch("agentos.worker_release.time.time", return_value=1000.0):
            self.assertEqual(self.refresh(releaser)["reason"], "worker_hosts_busy")
        with mock.patch("agentos.worker_release.time.time",
                        return_value=1000.0 + worker_release.HOLD_MAX_SECONDS), \
                self.assertRaisesRegex(DeployError, "busy hosts kept the old image"):
            self.refresh(releaser)

    def test_a_failed_canary_is_restored_and_nothing_else_moves(self):
        releaser = self.releaser(builds=[pushed(BUILT)])
        with mock.patch.object(worker_release, "_prove",
                               side_effect=worker_release.WorkerImageFailed("placement_drill_failed")):
            waiting = self.refresh(releaser)
        self.assertEqual(waiting["reason"], "worker_image_failed")
        self.assertIn("canary fly-claude", waiting["detail"])
        self.assertEqual(self.pins(), {"fly-claude": PINNED, "fly-codex": PINNED})
        self.assertEqual(releaser.api.rows["m1claude"]["config"]["image"], PINNED)
        self.assertEqual([machine for machine, _ in releaser.api.updates], ["m1claude", "m1claude"])

    def test_a_pin_changed_by_hand_is_never_overwritten(self):
        with self.assertRaisesRegex(worker_release.WorkerImageFailed, "hosts.json changed"):
            worker_release._write_pin(self.state, "fly-claude", BUILT, REBUILT)
        self.assertEqual(self.pins()["fly-claude"], PINNED)


class CheckCellPinTest(unittest.TestCase):
    def test_unchanged_verifier_and_disabled_refresh_keep_the_check_pin(self):
        env = worker_release.CHECK_IMAGE_ENV
        releaser = SimpleNamespace(config=SimpleNamespace(state_root="/state"))
        with mock.patch.object(worker_release, "enabled", return_value=True), \
                mock.patch.object(worker_release, "_check_drift", return_value=[]) as compare, \
                mock.patch.dict("os.environ", {env: PINNED}):
            self.assertEqual(worker_release.check_cell_env(releaser, CANDIDATE), {})
            compare.assert_called_once_with(releaser, CANDIDATE)
        with mock.patch.object(worker_release, "enabled", return_value=False), \
                mock.patch.object(worker_release, "_check_drift") as compare:
            self.assertEqual(worker_release.check_cell_env(releaser, CANDIDATE), {})
            compare.assert_not_called()

    def test_required_update_rejects_a_build_for_another_candidate(self):
        releaser = SimpleNamespace(config=SimpleNamespace(state_root="/state"),
                                  _attestation=lambda: {worker_release.BUILD_KEY:
                                                       {"commit": DEPLOYED, "image": BUILT}})
        with mock.patch.object(worker_release, "enabled", return_value=True), \
                mock.patch.object(worker_release, "_check_drift", return_value=["verifier changed"]), \
                self.assertRaisesRegex(worker_release.WorkerImageFailed, "candidate build and smoke"):
            worker_release.check_cell_env(releaser, CANDIDATE)

    def test_the_worker_smoke_imports_the_check_cell_verifier(self):
        imports = worker_release.smoke_spec().imports
        self.assertIn("agentos.runner.fly_verify", imports)
        self.assertIn("agentos.runner.linux_sandbox", imports)


class CanaryProofTest(unittest.TestCase):
    def prove(self, facts):
        with tempfile.TemporaryDirectory() as root:
            (Path(root) / "hosts.json").write_text(json.dumps({"hosts": [
                entry("fly-claude", "agentos-exec-claude", "claude", "m1claude")]}))
            transport = mock.Mock()
            transport.ensure_started.return_value = "m1claude"
            transport.run.side_effect = lambda host, argv, **kwargs: {"stdout": json.dumps(facts(argv[-1]))}
            releaser = SimpleNamespace(config=SimpleNamespace(state_root=Path(root)), _http=None)
            with mock.patch("agentos.runner.fly_exec.FlyExecTransport", return_value=transport), \
                    mock.patch("agentos.runner.fly_exec.version_canary") as canary:
                try:
                    worker_release._prove(releaser, "fly-claude", "token")
                finally:
                    transport.stop.assert_called_once()
            return transport, canary

    @staticmethod
    def facts(profile, **overrides):
        return {"host": "m1claude", "digest": hashlib.sha256(profile.encode()).hexdigest(),
                "write": True, "nft": True, "uid": 10001, "home": linux_sandbox.WORKER_HOME,
                "drill": {probe: state for probe, state in linux_sandbox.DRILL_PROBES}, **overrides}

    def test_the_canary_runs_the_launch_probe_and_the_engine_canary(self):
        transport, canary = self.prove(self.facts)
        argv = transport.run.call_args.args[1]
        self.assertEqual(argv[:4], ["python3", "-I", "-B", "-c"])
        self.assertEqual(argv[4], linux_sandbox._CONTAINMENT_PROBE)
        canary.assert_called_once()

    def test_an_unproven_cell_refuses_the_canary(self):
        with self.assertRaisesRegex(worker_release.WorkerImageFailed, "placement_drill_failed"):
            self.prove(lambda profile: self.facts(profile, drill={"failed": "write_outside"}))


if __name__ == "__main__":
    unittest.main()
