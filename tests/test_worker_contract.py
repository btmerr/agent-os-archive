"""The core refuses a release its pinned Fly worker images cannot run.

2026-10-30: the launch probe began calling linux_sandbox.placement_drill,
the hand-built worker image lacked it, and every Fly host parked. Disposable
sources and stubs only; no Fly, git remote or production state.
"""

import contextlib
import getpass
import io
import json
from pathlib import Path
import shutil
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from agentos import worker_release
from agentos.deploy import DeployError
import agentos.runner
from agentos.runner import linux_sandbox
from agentos.runner.host_lease import HostLease
from agentos.runner.remote import load_hosts
from agentos.runner.worker_contract import (
    CHECK_CELL_MODULES, check_image_findings, closures, drift, module_path, requirements,
    worker_findings, worker_programs)
from tests import test_worker_release as release_fixtures

ROOT = Path(__file__).resolve().parents[1]
SANDBOX = "agentos/runner/linux_sandbox.py"


def fly(tag):
    return SimpleNamespace(kind="fly", fly=SimpleNamespace(
        image=f"registry.fly.io/agentos-exec-claude:{tag}@sha256:" + "a" * 64))


def show_from(sources):
    """``show`` over {commit: {path: text}}; unknown commits raise LookupError."""
    def show(commit, path):
        if commit not in sources:
            raise LookupError(commit)
        return sources[commit].get(path, (ROOT / path).read_text(encoding="utf-8"))
    return show


class WorkerContractTest(unittest.TestCase):
    def test_worker_programs_name_what_the_worker_must_provide(self):
        needs = set()
        for relative in ("agentos/runner/linux_sandbox.py", "agentos/oracle/remote_turn.py"):
            for program in worker_programs((ROOT / relative).read_text(encoding="utf-8")):
                needs |= requirements(program, lambda dotted: module_path(ROOT, dotted) is not None)
        self.assertLessEqual({
            ("agentos.runner.linux_sandbox", "placement_drill"),
            ("agentos.runner.linux_sandbox", "egress_drill"),
            ("agentos.runner.linux_sandbox", "probe"),
            ("agentos.runner.linux_sandbox", "EgressIdentity"),
            # Nested inside the turn waiter, which imports nothing itself.
            ("agentos.oracle.remote_turn", "worker_turn"),
            ("agentos.oracle.remote_turn", "_save_session")}, needs)

    def test_getattr_with_a_default_is_a_tolerant_probe_not_a_requirement(self):
        program = ("from agentos.runner import remote\n"
                   "check=getattr(remote,'execution_effort_capability',None)\n")
        self.assertEqual(requirements(program, lambda dotted: dotted == "agentos.runner.remote"),
                         {("agentos.runner.remote", None)})

    def test_an_image_missing_a_called_name_is_refused_by_name(self):
        current = (ROOT / SANDBOX).read_text(encoding="utf-8")
        old = current.replace("def placement_drill(", "def _renamed_drill(")
        findings = worker_findings(ROOT, [fly("worker-0123456789ab")],
                                   show_from({"0123456789ab": {SANDBOX: old}}))
        self.assertEqual(findings, [
            "worker-0123456789ab lacks agentos.runner.linux_sandbox.placement_drill"])

    def test_an_image_built_from_the_current_tree_passes(self):
        self.assertEqual(worker_findings(ROOT, [fly("worker-0123456789ab")],
                                         show_from({"0123456789ab": {}})), [])

    def test_an_image_built_before_its_build_files_changed_is_refused(self):
        dockerfile = "containers/worker/Dockerfile"
        old = (ROOT / dockerfile).read_text(encoding="utf-8").replace("openssh-client ", "")
        findings = worker_findings(ROOT, [fly("worker-0123456789ab")],
                                   show_from({"0123456789ab": {dockerfile: old, "fly.exec.toml": None}}))
        self.assertEqual(findings, [
            "worker-0123456789ab was built before changes to fly.exec.toml, " + dockerfile])

    def test_untagged_unknown_or_moduleless_images_are_refused(self):
        findings = worker_findings(
            ROOT, [fly("worker-20261008"), fly("latest"), fly("worker-fedcba987654")],
            show_from({"fedcba987654": {SANDBOX: None}}))
        self.assertEqual(len(findings), 3)
        text = "\n".join(findings)
        self.assertIn("commit 20261008 is not in this repository", text)
        self.assertIn("latest@sha256:" + "a" * 64 + " has no worker-<commit> tag", text)
        self.assertIn("worker-fedcba987654 lacks agentos.runner.linux_sandbox", text)

    def test_a_changed_check_cell_verifier_is_drift(self):
        # 2026-11-04: df9ac79e changed runner/executor.py, the release rebuilt
        # nothing, and the check cell refused a command the core had planned.
        executor = "agentos/runner/executor.py"
        old = (ROOT / executor).read_text(encoding="utf-8") + "\n# older\n"
        self.assertEqual(drift(ROOT, [fly("worker-0123456789ab")],
                               show_from({"0123456789ab": {executor: old}})),
                         ["worker-0123456789ab predates changes to " + executor])
        self.assertEqual(drift(ROOT, [fly("worker-0123456789ab")], show_from({"0123456789ab": {}})), [])

    def test_a_changed_remote_supervisor_is_drift(self):
        # 2026-11-15: 99dec7b7 changed runner/remote.py, which a Fly worker runs
        # as `python3 -m agentos.runner.remote`; the release rebuilt nothing and
        # every gate re-issue kept failing on the old worker image.
        supervisor = "agentos/runner/remote.py"
        old = (ROOT / supervisor).read_text(encoding="utf-8") + "\n# older\n"
        self.assertEqual(drift(ROOT, [fly("worker-0123456789ab")],
                               show_from({"0123456789ab": {supervisor: old}})),
                         ["worker-0123456789ab predates changes to " + supervisor])

    def test_only_a_worker_dockerfile_with_the_label_provides_postgres(self):
        from agentos.runner.worker_contract import CELL_POSTGRES_LABEL, WORKER_DOCKERFILE, provides_postgres
        current = (ROOT / WORKER_DOCKERFILE).read_text(encoding="utf-8")
        self.assertTrue(provides_postgres(current))
        self.assertFalse(provides_postgres(current.replace(CELL_POSTGRES_LABEL + "\n", "")))
        self.assertFalse(provides_postgres(f"# {CELL_POSTGRES_LABEL}\n"))
        self.assertFalse(provides_postgres(None))

    def test_hosts_without_fly_images_need_no_check(self):
        ssh = SimpleNamespace(kind="ssh", fly=None)
        self.assertEqual(worker_findings(ROOT, [ssh], show_from({})), [])


class CheckImageContractTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.commit, self.candidate = "0123456789ab", "b" * 40
        self.image = fly("worker-" + self.commit).fly.image
        for commit in (self.commit, self.candidate):
            for relative in CHECK_CELL_MODULES:
                path = self.root / commit / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("# matching verifier\n", encoding="utf-8")

    def show(self, commit, relative):
        root = self.root / commit
        if not root.is_dir():
            raise LookupError(commit)
        path = root / relative
        return path.read_text(encoding="utf-8") if path.is_file() else None

    def test_each_verifier_change_names_the_check_image_and_file(self):
        for relative in CHECK_CELL_MODULES:
            with self.subTest(relative=relative):
                path = self.root / self.candidate / relative
                path.write_text("# newer verifier\n", encoding="utf-8")
                self.assertEqual(check_image_findings(self.candidate, self.image, self.show), [
                    f"check image worker-{self.commit} predates changes to {relative}"])
                path.write_text("# matching verifier\n", encoding="utf-8")

    def test_matching_verifiers_ignore_unrelated_source_changes(self):
        (self.root / self.candidate / SANDBOX).write_text("# changed worker program\n")
        self.assertEqual(check_image_findings(self.candidate, self.image, self.show), [])

    def test_added_and_removed_verifier_files_are_changes(self):
        for commit in (self.commit, self.candidate):
            (self.root / commit / CHECK_CELL_MODULES[0]).unlink()
            self.assertEqual(bool(check_image_findings(self.candidate, self.image, self.show)),
                             commit == self.commit)

    def test_an_untagged_pin_is_unproven_and_no_pin_has_nothing_to_compare(self):
        show = mock.Mock(side_effect=AssertionError("bootstrap has no source commit"))
        bootstrap = fly("bootstrap").fly.image
        (finding,) = check_image_findings(self.candidate, bootstrap, show)
        self.assertIn("has no worker-<commit> tag", finding)
        self.assertEqual(check_image_findings(self.candidate, "", show), [])
        show.assert_not_called()

    def test_an_unknown_image_commit_reports_the_unavailable_source(self):
        findings = check_image_findings(self.candidate, fly("worker-fedcba987654").fly.image, self.show)
        self.assertEqual(findings, [
            "check image worker-fedcba987654: source commit fedcba987654 is not in this repository"])


#: A disposable source graph: a relative import, a cycle (remote <-> net), a
#: package initializer that imports, function-local imports (remote ->
#: engines.claude, the engine adapter claude -> usage, policy -> service), an
#: embedded program (linux_sandbox) and a core-only module no entry point
#: reaches (core_release).
GRAPH = {
    "agentos/__init__.py": "",
    "agentos/runner/__init__.py": "from agentos import paths\n",
    "agentos/paths.py": "",
    "agentos/runner/remote.py": ("from .net import send\n\n\ndef adapters():\n"
                                 "    from ..engines import claude\n    return claude\n"),
    "agentos/runner/net.py": "import agentos.runner.remote\nsend = None\n",
    "agentos/engines/__init__.py": "from .base import Engine\n",
    "agentos/engines/base.py": "Engine = object\n",
    "agentos/engines/claude.py": "from . import base\n\n\ndef run():\n    from ..usage import meter\n    return meter\n",
    "agentos/usage.py": "meter = None\n",
    "agentos/runner/fly_verify.py": "from agentos.runner import verify\n",
    "agentos/runner/verify.py": "from .. import policy\n",
    "agentos/runner/executor.py": "",
    "agentos/policy.py": "from .ids import digest\n\n\ndef coerce():\n    from .service import ask\n    return ask\n",
    "agentos/ids.py": "digest = None\n",
    "agentos/service.py": "ask = None\n",
    "agentos/core_release.py": "from . import service\n",
    "agentos/runner/linux_sandbox.py": 'PROBE = "from agentos.runner import probe_lib\\nprobe_lib.run()\\n"\n',
    "agentos/runner/probe_lib.py": "def run():\n    pass\n",
}
INITIALIZERS = {"agentos/__init__.py", "agentos/runner/__init__.py", "agentos/paths.py"}
#: Repository modules no worker or cell entry point reaches.
CORE_ONLY = ("agentos/__main__.py", "agentos/storage/migration.py")


class SourceGraphTest(unittest.TestCase):
    commit, candidate = "0123456789ab", "b" * 40

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.base = Path(directory.name)
        self.image = fly("worker-" + self.commit)

    def tree(self, name, changes=None):
        """GRAPH under ``name`` with ``changes`` ({path: text or None})."""
        files = {**GRAPH, **(changes or {})}
        for relative, text in files.items():
            if text is not None:
                path = self.base / name / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text, encoding="utf-8")
        return self.base / name

    def show(self, commit, relative):
        root = self.base / commit
        if not root.is_dir():
            raise LookupError(commit)
        return (root / relative).read_text(encoding="utf-8") if (root / relative).is_file() else None

    def findings(self, changes=None):
        """(drift, check image findings) for a pinned commit with ``changes``."""
        self.tree(self.commit, changes)
        return (drift(self.base / self.candidate, [self.image], self.show),
                check_image_findings(self.candidate, self.image.fly.image, self.show))

    def test_closures_follow_relative_package_and_cyclic_imports_from_each_entry_point(self):
        self.tree(self.candidate)
        found = closures(lambda relative: self.show(self.candidate, relative))
        self.assertEqual(found, {
            "remote": INITIALIZERS | {
                "agentos/runner/remote.py", "agentos/runner/net.py", "agentos/engines/__init__.py",
                "agentos/engines/base.py", "agentos/engines/claude.py", "agentos/usage.py"},
            "check_cell": INITIALIZERS | {
                "agentos/runner/fly_verify.py", "agentos/runner/verify.py", "agentos/runner/executor.py",
                "agentos/policy.py", "agentos/ids.py", "agentos/service.py"},
            "programs": INITIALIZERS | {"agentos/runner/probe_lib.py"}})

    def test_changed_added_and_removed_reachable_code_is_drift(self):
        self.tree(self.candidate, {"agentos/engines/claude.py": "from . import base, extra\n",
                                   "agentos/engines/extra.py": ""})
        cases = {
            "changed": ({"agentos/engines/claude.py": "from . import base, extra\n",
                         "agentos/engines/extra.py": "",
                         "agentos/runner/probe_lib.py": "def run():\n    return 1\n"},
                        ["agentos/runner/probe_lib.py"]),
            "added": ({}, ["agentos/engines/claude.py", "agentos/engines/extra.py"]),
            "removed": ({"agentos/engines/claude.py": "from . import base, legacy\n",
                         "agentos/engines/legacy.py": ""},
                        ["agentos/engines/claude.py", "agentos/engines/extra.py",
                         "agentos/engines/legacy.py"]),
        }
        for label, (changes, paths) in cases.items():
            with self.subTest(label):
                shutil.rmtree(self.base / self.commit, ignore_errors=True)
                drifted, cell = self.findings(changes)
                self.assertEqual(drifted, [f"worker-{self.commit} predates changes to {', '.join(paths)}"])
                self.assertEqual(cell, [])

    def test_core_only_edits_and_matching_code_pass(self):
        self.tree(self.candidate)
        self.assertEqual(self.findings(), ([], []))
        self.assertEqual(self.findings({"agentos/core_release.py": "from . import service, policy\n"}), ([], []))

    def test_remote_only_dependency_drifts_the_worker_but_not_the_check_image(self):
        self.tree(self.candidate)
        drifted, cell = self.findings({"agentos/runner/net.py": "import agentos.runner.remote\nsend = 1\n"})
        self.assertEqual(drifted, [f"worker-{self.commit} predates changes to agentos/runner/net.py"])
        self.assertEqual(cell, [])

    def test_a_transitive_verifier_dependency_names_the_check_image(self):
        self.tree(self.candidate)
        drifted, cell = self.findings({"agentos/ids.py": "digest = 1\n"})
        self.assertEqual(cell, [f"check image worker-{self.commit} predates changes to agentos/ids.py"])
        self.assertEqual(drifted, [f"worker-{self.commit} predates changes to agentos/ids.py"])

    def test_a_reached_engine_adapters_function_local_dependency_is_drift(self):
        # claude.run imports usage inside a function, outside the runner
        # package; the worker may call it, so usage is worker code.
        self.tree(self.candidate)
        read = lambda relative: self.show(self.candidate, relative)
        self.assertIn("agentos/usage.py", closures(read)["remote"])
        drifted, cell = self.findings({"agentos/usage.py": "meter = 1\n"})
        self.assertEqual(drifted, [f"worker-{self.commit} predates changes to agentos/usage.py"])
        self.assertEqual(cell, [])

    def test_a_core_function_local_dependency_of_the_verifier_is_drift(self):
        # policy.coerce imports service inside a function.
        self.tree(self.candidate)
        drifted, cell = self.findings({"agentos/service.py": "ask = 1\n"})
        self.assertEqual(drifted, [f"worker-{self.commit} predates changes to agentos/service.py"])
        self.assertEqual(cell, [f"check image worker-{self.commit} predates changes to agentos/service.py"])

    def test_the_repository_closures_follow_function_local_imports_and_skip_unreached_modules(self):
        read = lambda relative: (ROOT / relative).read_text(encoding="utf-8") if (ROOT / relative).is_file() else None
        found = closures(read)
        # The engine adapters run on the worker but are imported in a function.
        self.assertLessEqual({"agentos/runner/remote.py", "agentos/runner/claude.py",
                              "agentos/runner/__init__.py", "agentos/__init__.py"}, found["remote"])
        self.assertLessEqual({"agentos/runner/fly_verify.py", "agentos/runner/sandbox.py"}, found["check_cell"])
        self.assertLessEqual({"agentos/runner/linux_sandbox.py", "agentos/oracle/remote_turn.py"},
                             found["programs"])
        # Function-local imports reach these, so their edits are drift.
        self.assertLessEqual({"agentos/service.py", "agentos/brain.py", "agentos/core_release.py",
                              "agentos/server.py"}, found["check_cell"])
        for relative in CORE_ONLY:
            self.assertTrue((ROOT / relative).is_file(), relative)
            self.assertNotIn(relative, frozenset().union(*found.values()))


class DriftReleaseTest(unittest.TestCase):
    """Host drift is optional; verifier drift requires a successful check build."""

    CLAUDE = "agentos/runner/claude.py"

    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="agentos-worker-contract-")
        self.addCleanup(directory.cleanup)
        self.state = Path(directory.name)
        (self.state / "policy.json").write_text(json.dumps({worker_release.POLICY_KEY: True}))
        self.enterContext(mock.patch.dict("os.environ", {
            worker_release.CHECK_IMAGE_ENV: release_fixtures.PINNED}))
        (self.state / "hosts.json").write_text(json.dumps({"hosts": [
            release_fixtures.entry("fly-claude", "agentos-exec-claude", "claude", "m1claude"),
            release_fixtures.entry("fly-codex", "agentos-exec-codex", "codex", "m2codex")]}))
        self.proved = []
        self.enterContext(mock.patch.object(worker_release, "_prove",
                                             side_effect=lambda releaser, name, token: self.proved.append(name)))

    def releaser(self, builds, old=None):
        """A fake releaser whose pinned commit differs from ROOT by ``old``;
        by default only in a worker adapter reached through a function."""
        releaser = release_fixtures.FakeReleaser(self.state, builds=builds)
        if old is None:
            old = {self.CLAUDE: (ROOT / self.CLAUDE).read_text(encoding="utf-8") + "\n# older\n"}
        releaser.sources[release_fixtures.OLD] = old
        return releaser

    def refresh(self, releaser):
        hosts = load_hosts(self.state)
        return worker_release.refresh(releaser, ROOT, hosts, worker_findings(ROOT, hosts, releaser._source_at),
                                      candidate=release_fixtures.CANDIDATE,
                                      deployed=release_fixtures.DEPLOYED, token="token")

    def pins(self):
        return {host.name: host.fly.image for host in load_hosts(self.state)}

    def test_drift_rebuilds_and_repins_idle_hosts_and_a_busy_host_keeps_its_pin_without_a_hold(self):
        built, pinned = release_fixtures.BUILT, release_fixtures.PINNED
        releaser = self.releaser([release_fixtures.pushed(built)])
        self.assertEqual(drift(ROOT, load_hosts(self.state), releaser._source_at),
                         [f"worker-{release_fixtures.OLD} predates changes to {self.CLAUDE}"])
        busy = HostLease(self.state, "fly-codex")
        self.assertTrue(busy.acquire(0.0))
        try:
            self.assertIsNone(self.refresh(releaser))
        finally:
            busy.release()
        self.assertEqual(self.pins(), {"fly-claude": built, "fly-codex": pinned})
        self.assertEqual(worker_release.check_cell_env(releaser, release_fixtures.CANDIDATE),
                         {worker_release.CHECK_IMAGE_ENV: built})
        self.assertEqual((len(releaser.builds), self.proved), (1, ["fly-claude"]))
        self.assertNotIn(worker_release.HOLD_KEY, releaser.data)
        # Once idle the stale host moves; the refreshed images are compatible.
        self.assertIsNone(self.refresh(releaser))
        self.assertEqual(set(self.pins().values()), {built})
        hosts = load_hosts(self.state)
        self.assertEqual((worker_findings(ROOT, hosts, releaser._source_at),
                          drift(ROOT, hosts, releaser._source_at)), ([], []))

    def test_verifier_drift_requires_a_build_but_host_repin_failure_remains_optional(self):
        failures = {
            "build": ([(1, "error: builder unavailable")], {"_record_pins": mock.DEFAULT},
                      "worker image build exited 1"),
            "repin": ([release_fixtures.pushed(release_fixtures.BUILT)],
                      {"_write_pin": mock.Mock(side_effect=OSError("disk full"))}, "OSError: disk full"),
            "canary": ([release_fixtures.pushed(release_fixtures.BUILT)],
                       {"_prove": mock.Mock(side_effect=worker_release.WorkerImageFailed("drill"))},
                       "canary fly-claude refused"),
        }
        for label, (builds, patches, detail) in failures.items():
            with self.subTest(label), mock.patch.multiple(worker_release, **patches):
                releaser = self.releaser(builds)
                waiting = self.refresh(releaser)
                if label == "build":
                    self.assertEqual(waiting["reason"], "check_image_update_failed")
                else:
                    self.assertIsNone(waiting)
                    self.assertEqual(worker_release.check_cell_env(releaser, release_fixtures.CANDIDATE),
                                     {worker_release.CHECK_IMAGE_ENV: release_fixtures.BUILT})
                record = releaser.data[worker_release.FAILURES_KEY]
                self.assertIn(detail, record["detail"])
                self.assertEqual(record["drift"], [
                    f"worker-{release_fixtures.OLD} predates changes to {self.CLAUDE}"])
                self.assertNotIn(worker_release.HOLD_KEY, releaser.data)
                self.assertEqual(set(self.pins().values()), {release_fixtures.PINNED})

    def test_a_drift_only_repin_whose_new_image_is_unchecked_does_not_hold(self):
        releaser = self.releaser([release_fixtures.pushed(release_fixtures.BUILT)])
        del releaser.sources[release_fixtures.CANDIDATE[:12]]
        self.assertIsNone(self.refresh(releaser))
        self.assertIn("not in this repository", releaser.data[worker_release.FAILURES_KEY]["detail"])
        self.assertNotIn(worker_release.HOLD_KEY, releaser.data)

    def test_a_core_only_edit_builds_nothing(self):
        old = {relative: (ROOT / relative).read_text(encoding="utf-8") + "\n# older\n"
               for relative in CORE_ONLY}
        releaser = self.releaser([], old=old)
        with mock.patch.object(worker_release, "_built", side_effect=AssertionError("no build")):
            self.assertIsNone(self.refresh(releaser))
        self.assertEqual((releaser.builds, releaser.data), ([], {}))

    def test_only_a_missing_name_holds_the_core_bounded(self):
        renamed = {SANDBOX: (ROOT / SANDBOX).read_text(encoding="utf-8").replace(
            "def placement_drill(", "def _renamed_drill(")}
        releaser = self.releaser([(1, "error: builder unavailable")], old=renamed)
        self.assertEqual(self.refresh(releaser)["reason"], "worker_image_failed")
        releaser = self.releaser([release_fixtures.pushed(release_fixtures.BUILT)], old=renamed)
        releaser.api.rows["m2codex"]["state"] = "started"
        with mock.patch("agentos.worker_release.time.time", return_value=1000.0):
            waiting = self.refresh(releaser)
        self.assertEqual((waiting["reason"], waiting["hold_max_seconds"]),
                         ("worker_hosts_busy", worker_release.HOLD_MAX_SECONDS))
        self.assertEqual(self.pins()["fly-codex"], release_fixtures.PINNED)
        with mock.patch("agentos.worker_release.time.time",
                        return_value=1000.0 + worker_release.HOLD_MAX_SECONDS), \
                self.assertRaisesRegex(DeployError, "busy hosts kept the old image"):
            self.refresh(releaser)


class ReleaseRefusalTest(unittest.TestCase):
    def releaser(self, state_root):
        from agentos.core_release import CoreReleaser
        releaser = object.__new__(CoreReleaser)
        releaser.config = SimpleNamespace(state_root=state_root)
        return releaser

    def test_the_release_refuses_a_candidate_the_pinned_image_cannot_run(self):
        from agentos.deploy import DeployError
        releaser = self.releaser(Path("/unused"))
        old = (ROOT / SANDBOX).read_text(encoding="utf-8").replace(
            "def placement_drill(", "def _renamed_drill(")
        releaser._source_at = show_from({"0123456789ab": {SANDBOX: old}})
        with mock.patch("agentos.runner.remote.load_hosts", return_value=(fly("worker-0123456789ab"),)), \
                self.assertRaises(DeployError) as caught:
            releaser._check_worker_images(ROOT)
        self.assertIn("worker image refused", str(caught.exception))
        self.assertIn("placement_drill", str(caught.exception))
        releaser._source_at = show_from({"0123456789ab": {}})
        with mock.patch("agentos.runner.remote.load_hosts", return_value=(fly("worker-0123456789ab"),)):
            releaser._check_worker_images(ROOT)

    def test_an_invalid_host_registry_refuses_rather_than_skipping_the_check(self):
        from agentos.deploy import DeployError
        from agentos.runner.remote import HostConfigError
        releaser = self.releaser(Path("/unused"))
        with mock.patch("agentos.runner.remote.load_hosts",
                        side_effect=HostConfigError("hosts.json_invalid")), \
                self.assertRaisesRegex(DeployError, "worker images unchecked"):
            releaser._check_worker_images(ROOT)


class ProbeWorkerErrorTest(unittest.TestCase):
    def test_a_worker_without_a_called_name_reports_it_and_stays_refused(self):
        stale = SimpleNamespace(EgressIdentity=lambda uid, gid: (uid, gid),
                                probe=lambda identity: (True, ""), NFT="/bin/true")
        profile = json.dumps({"user": getpass.getuser()})
        out = io.StringIO()
        with mock.patch.object(agentos.runner, "linux_sandbox", stale), \
                mock.patch("sys.argv", ["probe", profile]), contextlib.redirect_stdout(out):
            exec(compile(linux_sandbox._CONTAINMENT_PROBE, "<probe>", "exec"), {"__name__": "__main__"})
        facts = json.loads(out.getvalue())
        self.assertIn("placement_drill", facts["worker_error"])
        detail = linux_sandbox._unproven_fact(facts, "digest")
        self.assertTrue(detail.startswith("worker_image_incompatible:AttributeError"), detail)


if __name__ == "__main__":
    unittest.main()
