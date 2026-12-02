"""Real-git proof for bounded mechanical redelivery.

Swept 2026-08-08 against the merge-time recompose-and-reverify step
(_record_recompose_blockage / recompose_reverify_failed): redelivery
operates on an already-reviewed exact head, so the reverify step sits
upstream of everything asserted here; all 6 proofs run green against
the candidate unchanged — no pin in this lane constrains the old
composition-only gate.
"""

import ast
import json
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from agentos.access_broker import AccessBroker
from agentos.runner.deliver import PullRequestRecord
from agentos.runner.worktrees import WorktreeManager
from agentos.service import MissionService
from tests.factories import NativeGraphCase
from tests.native_case import NativeCase


def git(cwd: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args], cwd=cwd, text=True, capture_output=True, check=True)
    return result.stdout.strip()


class AuthenticatedFetchContractTest(unittest.TestCase):
    @patch("agentos.runner.worktrees.subprocess.run")
    def test_authenticated_git_uses_gh_helper_with_home(self, run):
        run.return_value = subprocess.CompletedProcess([], 0, "", "")

        WorktreeManager._run_git(
            Path("/tmp"), "fetch", "origin", "main",
            github_credentials=True)

        argv = run.call_args.args[0]
        environment = run.call_args.kwargs["env"]
        self.assertIn("credential.helper=", argv)
        self.assertIn(
            "credential.https://github.com.helper=!gh auth git-credential",
            argv,
        )
        self.assertTrue(environment["HOME"].startswith("/"))


class MechanicalRedeliveryTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.origin = root / "origin.git"
        self.repo = root / "repo"
        self.allocations = root / "worktrees"
        subprocess.run(["git", "init", "--bare", self.origin],
                       capture_output=True, check=True)
        subprocess.run(["git", "init", "-b", "main", self.repo],
                       capture_output=True, check=True)
        git(self.repo, "config", "user.name", "Test")
        git(self.repo, "config", "user.email", "test@example.test")
        git(self.repo, "remote", "add", "origin", self.origin.as_posix())
        (self.repo / "base.txt").write_text("one\ntwo\nthree\n")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-m", "base")
        git(self.repo, "push", "-u", "origin", "main")
        self.base = git(self.repo, "rev-parse", "HEAD")
        self.manager = WorktreeManager(
            repository_root=self.repo, allocation_root=self.allocations)
        self.allocation = self.manager.allocate(
            run_id="run1", base_commit=self.base,
            branch_name="agentos/redelivery-test")
        self.worktree = Path(self.allocation.worktree_path)
        git(self.worktree, "config", "user.name", "Test")
        git(self.worktree, "config", "user.email", "test@example.test")

    def tearDown(self):
        self.temp.cleanup()

    def _candidate(self, *, same_file: bool = False) -> str:
        (self.worktree / "candidate.txt").write_text("reviewed\n")
        if same_file:
            (self.worktree / "base.txt").write_text("ONE\ntwo\nthree\n")
        git(self.worktree, "add", ".")
        git(self.worktree, "commit", "-m", "candidate")
        return git(self.worktree, "rev-parse", "HEAD")

    def _advance_main(self, *, same_file: bool = False) -> str:
        if same_file:
            (self.repo / "base.txt").write_text("one\ntwo\nthree\nfour\n")
        else:
            (self.repo / "main.txt").write_text("advanced\n")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-m", "advance main")
        git(self.repo, "push", "origin", "main")
        return git(self.repo, "rev-parse", "HEAD")

    def test_clean_equivalent_redelivery(self):
        candidate = self._candidate()
        new_base = self._advance_main()
        result = self.manager.mechanical_redelivery(
            self.allocation, expected_head=candidate, old_base=self.base,
            new_base=new_base, base_branch="main",
            canonical_argv=["python3", "-c", "pass"])
        self.assertEqual(result["disposition"], "ready_to_push", result)
        self.assertTrue(result["diff_of_diffs"]["equivalent"])
        self.assertEqual(result["canonical_result"]["exit_code"], 0)
        self.assertNotEqual(result["new_head"], candidate)

    def test_content_delta_is_rolled_back(self):
        candidate = self._candidate(same_file=True)
        new_base = self._advance_main(same_file=True)
        result = self.manager.mechanical_redelivery(
            self.allocation, expected_head=candidate, old_base=self.base,
            new_base=new_base, base_branch="main",
            canonical_argv=["python3", "-c", "pass"])
        self.assertEqual(result["disposition"], "content_delta", result)
        self.assertFalse(result["diff_of_diffs"]["equivalent"])
        self.assertTrue(result["rollback"]["ok"])
        self.assertEqual(git(self.worktree, "rev-parse", "HEAD"), candidate)
        self.assertEqual(git(self.worktree, "status", "--porcelain"), "")

    def test_textual_conflict_restores_reviewed_candidate(self):
        (self.worktree / "base.txt").write_text("candidate\ntwo\nthree\n")
        git(self.worktree, "add", "base.txt")
        git(self.worktree, "commit", "-m", "candidate conflict")
        candidate = git(self.worktree, "rev-parse", "HEAD")
        (self.repo / "base.txt").write_text("main\ntwo\nthree\n")
        git(self.repo, "add", "base.txt")
        git(self.repo, "commit", "-m", "main conflict")
        git(self.repo, "push", "origin", "main")
        new_base = git(self.repo, "rev-parse", "HEAD")
        result = self.manager.mechanical_redelivery(
            self.allocation, expected_head=candidate, old_base=self.base,
            new_base=new_base, base_branch="main",
            canonical_argv=["python3", "-c", "pass"])
        self.assertEqual(result["disposition"], "textual_conflicts", result)
        self.assertIn("base.txt", result["conflicts"])
        self.assertTrue(result["rollback"]["ok"])
        self.assertEqual(git(self.worktree, "rev-parse", "HEAD"), candidate)
        self.assertEqual(git(self.worktree, "status", "--porcelain"), "")

    def test_red_verification_fails_closed_and_rolls_back(self):
        candidate = self._candidate()
        new_base = self._advance_main()
        result = self.manager.mechanical_redelivery(
            self.allocation, expected_head=candidate, old_base=self.base,
            new_base=new_base, base_branch="main",
            canonical_argv=["python3", "-c", "raise SystemExit(7)"])
        self.assertEqual(result["disposition"], "canonical_gate_failed", result)
        self.assertEqual(result["canonical_result"]["exit_code"], 7)
        self.assertTrue(result["rollback"]["ok"])
        self.assertEqual(git(self.worktree, "rev-parse", "HEAD"), candidate)

    def test_unavailable_verification_fails_before_push_ready(self):
        candidate = self._candidate()
        new_base = self._advance_main()
        result = self.manager.mechanical_redelivery(
            self.allocation, expected_head=candidate, old_base=self.base,
            new_base=new_base, base_branch="main", canonical_argv=[])
        self.assertEqual(result["disposition"],
                         "canonical_gate_unavailable", result)
        self.assertTrue(result["rollback"]["ok"])
        self.assertEqual(git(self.worktree, "rev-parse", "HEAD"), candidate)


MODULES = "agentos/architecture_modules.json"
REGISTRY = "agentos/feature_registry.py"
DOCUMENT = "docs/FEATURES.md"
RENDER = ("import importlib.util, sys\n"
          "spec = importlib.util.spec_from_file_location('fixture_features', sys.argv[1])\n"
          "module = importlib.util.module_from_spec(spec)\n"
          "sys.modules[spec.name] = module\n"
          "spec.loader.exec_module(module)\n"
          "sys.stdout.write(module.render_document())\n")
# The canonical gate inspects the tree it was handed: the expected module
# order and feature sections, and no merge markers anywhere it reads.
GATE = ("import json, pathlib, sys\n"
        "expected = json.loads(sys.argv[1])\n"
        "modules = pathlib.Path('agentos/architecture_modules.json').read_text()\n"
        "registry = pathlib.Path('agentos/feature_registry.py').read_text()\n"
        "document = pathlib.Path('docs/FEATURES.md').read_text()\n"
        "paths = [entry['path'] for entry in json.loads(modules)['modules']]\n"
        "print(paths)\n"
        "ok = (paths == expected['modules'] and '<<<<<<<' not in modules + registry + document\n"
        "      and all(f'id=\"{i}\"' in registry and f'## {i} ' in document for i in expected['features']))\n"
        "raise SystemExit(0 if ok else 9)\n")


def module_map(*paths: str, purposes: dict | None = None) -> str:
    """The module map in ``regenerate_module_map``'s exact entry layout."""
    entries = ",\n".join(json.dumps(
        {"path": path, "purpose": (purposes or {}).get(path, f"{path} fixture.")}, indent=1)
        for path in paths)
    return ('{\n "schema": "agentos-architecture-modules.v1",\n "version": 1,\n'
            ' "modules": [\n' + entries + "\n ]\n}\n")


def with_feature(source: str, identity: str, title: str = "Fixture feature") -> str:
    """Append one literal Feature after the registry's last FEATURES entry."""
    node = next(n for n in ast.parse(source).body
                if isinstance(n, ast.AnnAssign) and n.target.id == "FEATURES")
    lines = source.splitlines(keepends=True)
    end = node.value.elts[-1].end_lineno
    entry = (f'    Feature(\n        id="{identity}", title="{title}", owner="runtime",\n'
             f'        summary="{title}.", modules=("agentos/alpha.py",)),\n')
    return "".join(lines[:end]) + entry + "".join(lines[end:])


def render(root: Path) -> str:
    return subprocess.run(
        [sys.executable, "-I", "-B", "-c", RENDER, str(root / REGISTRY)],
        text=True, capture_output=True, check=True).stdout


class RegistryCompositionRedeliveryTest(unittest.TestCase):
    """Disjoint architecture and feature additions compose on redelivery;
    modifications, repeated identities and unexplained doc edits still stop.

    Reuses ``MechanicalRedeliveryTest``'s disposable origin, main checkout
    and allocated worktree, then lands the real feature registry, a small
    module map and the rendered feature document on the shared base."""

    def setUp(self):
        MechanicalRedeliveryTest.setUp(self)
        self.addCleanup(MechanicalRedeliveryTest.tearDown, self)
        registry = Path(__file__).resolve().parent.parent / REGISTRY
        (self.repo / "agentos").mkdir()
        (self.repo / "docs").mkdir()
        (self.repo / REGISTRY).write_text(registry.read_text(encoding="utf-8"))
        (self.repo / MODULES).write_text(module_map("agentos/alpha.py"))
        (self.repo / DOCUMENT).write_text(render(self.repo))
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-m", "registries")
        git(self.repo, "push", "origin", "main")
        self.base = git(self.repo, "rev-parse", "HEAD")
        git(self.worktree, "merge", "--ff-only", self.base)

    def _restart(self):
        git(self.repo, "reset", "--hard", self.base)
        git(self.repo, "push", "--force", "origin", "main")
        git(self.worktree, "reset", "--hard", self.base)

    def _change(self, root: Path, *, modules: str | None = None, features=(),
                edit=None, document_suffix: str = "", base_text: str | None = None) -> str:
        """Commit one side as a well-behaved Build would: registry edits,
        then the document regenerated from that side's own registry."""
        if modules is not None:
            (root / MODULES).write_text(modules)
        source = (root / REGISTRY).read_text()
        source = edit(source) if edit else source
        for identity, title in features:
            source = with_feature(source, identity, title)
        (root / REGISTRY).write_text(source)
        (root / DOCUMENT).write_text(render(root) + document_suffix)
        if base_text is not None:
            (root / "base.txt").write_text(base_text)
        git(root, "add", ".")
        git(root, "commit", "-m", f"change {root.name}")
        if root == self.repo:
            git(root, "push", "origin", "main")
        return git(root, "rev-parse", "HEAD")

    def _redeliver(self, candidate: str, new_base: str, gate: list[str]):
        return self.manager.mechanical_redelivery(
            self.allocation, expected_head=candidate, old_base=self.base,
            new_base=new_base, base_branch="main", canonical_argv=gate)

    def _assert_refused(self, result, candidate, reason=None):
        self.assertEqual(result["disposition"], "textual_conflicts", result)
        if reason is not None:
            self.assertIn(reason, result["registry_composition"]["refused"])
        self.assertIsNone(result["new_head"])
        self.assertTrue(result["rollback"]["ok"])
        self.assertEqual(git(self.worktree, "rev-parse", "HEAD"), candidate)
        self.assertEqual(git(self.worktree, "status", "--porcelain"), "")

    def _assert_delivered(self, result, candidate):
        self.assertEqual(result["disposition"], "ready_to_push", result)
        self.assertTrue(result["diff_of_diffs"]["equivalent"])
        self.assertEqual(result["canonical_result"]["exit_code"], 0, result)
        new_head = git(self.worktree, "rev-parse", "HEAD")
        self.assertEqual(result["new_head"], new_head)
        self.assertEqual(result["registry_composition"]["resulting_head"], new_head)
        self.assertEqual(git(self.worktree, "rev-parse", "HEAD^1"), candidate)
        self.assertEqual(git(self.worktree, "status", "--porcelain"), "")
        self.assertEqual((self.worktree / DOCUMENT).read_text(), render(self.worktree))

    def test_architecture_additions_compose_for_the_gate(self):
        candidate = self._change(
            self.worktree, modules=module_map("agentos/alpha.py", "agentos/beta.py"))
        new_base = self._change(
            self.repo, modules=module_map("agentos/alpha.py", "agentos/gamma.py"))
        expected = {"modules": ["agentos/alpha.py", "agentos/gamma.py", "agentos/beta.py"],
                    "features": []}
        result = self._redeliver(candidate, new_base,
                                 ["python3", "-c", GATE, json.dumps(expected)])
        self._assert_delivered(result, candidate)
        self.assertIn(MODULES, result["conflicts"])
        self.assertEqual(result["registry_composition"]["paths"], [MODULES, DOCUMENT])
        self.assertEqual(result["diff_of_diffs"]["allowed_mechanical_changes"], [MODULES, DOCUMENT])
        self.assertIn(str(expected["modules"]), result["canonical_result"]["output"])
        self.assertEqual((self.worktree / MODULES).read_text(), module_map(*expected["modules"]))

    def test_architecture_modification_and_same_key_additions_are_refused(self):
        cases = {
            "add_modify": ((("agentos/alpha.py", "agentos/beta.py"), {}),
                           (("agentos/alpha.py", "agentos/gamma.py"),
                            {"agentos/alpha.py": "Changed on main."}),
                           "existing architecture entries"),
            "same_key": ((("agentos/alpha.py", "agentos/beta.py"), {}),
                         (("agentos/alpha.py", "agentos/beta.py"),
                          {"agentos/beta.py": "Main's beta."}),
                         "same architecture identity"),
            "identical_same_key": ((("agentos/alpha.py", "agentos/beta.py", "agentos/delta.py"), {}),
                                   (("agentos/alpha.py", "agentos/beta.py", "agentos/gamma.py"), {}),
                                   "same architecture identity"),
        }
        for name, (ours, theirs, reason) in cases.items():
            with self.subTest(name):
                self._restart()
                candidate = self._change(self.worktree, modules=module_map(*ours[0], purposes=ours[1]))
                new_base = self._change(self.repo, modules=module_map(*theirs[0], purposes=theirs[1]))
                result = self._redeliver(candidate, new_base, ["python3", "-c", "pass"])
                self._assert_refused(result, candidate, reason)
                self.assertIn(MODULES, result["conflicts"])
        with self.subTest("identical_same_key_clean_merge"):
            self._restart()
            same = module_map("agentos/alpha.py", "agentos/beta.py")
            candidate = self._change(self.worktree, modules=same)
            new_base = self._change(self.repo, modules=same)
            result = self._redeliver(candidate, new_base, ["python3", "-c", "pass"])
            self.assertEqual(result["disposition"], "content_delta", result)
            self.assertEqual(git(self.worktree, "rev-parse", "HEAD"), candidate)

    def test_feature_additions_compose_and_regenerate_documentation(self):
        candidate = self._change(self.worktree, features=[("FEAT-035", "Candidate feature")])
        new_base = self._change(self.repo, features=[("FEAT-034", "Main feature")])
        expected = {"modules": ["agentos/alpha.py"], "features": ["FEAT-034", "FEAT-035"]}
        result = self._redeliver(candidate, new_base,
                                 ["python3", "-c", GATE, json.dumps(expected)])
        self._assert_delivered(result, candidate)
        self.assertEqual(result["conflicts"], [REGISTRY, DOCUMENT])
        self.assertEqual(result["registry_composition"]["paths"], [REGISTRY, DOCUMENT])
        registry = (self.worktree / REGISTRY).read_text()
        self.assertLess(registry.index('id="FEAT-033"'), registry.index('id="FEAT-034"'))
        self.assertLess(registry.index('id="FEAT-034"'), registry.index('id="FEAT-035"'))
        document = (self.worktree / DOCUMENT).read_text()
        self.assertIn("## FEAT-034 — Main feature", document)
        self.assertIn("## FEAT-035 — Candidate feature", document)

    def test_feature_modification_same_key_and_unexplained_documentation_are_refused(self):
        def modify(source):
            return source.replace('title="Runtime policy"', 'title="Runtime settings"')

        def executable(source):
            return source.replace('"agent_api": "GET', '"agent_api":  "GET')

        cases = {
            "add_modify": (dict(features=[("FEAT-035", "Candidate")]),
                           dict(features=[("FEAT-034", "Main")], edit=modify),
                           "existing feature entries"),
            "same_key": (dict(features=[("FEAT-034", "Candidate")]),
                         dict(features=[("FEAT-034", "Main")]), "same feature identity"),
            "identical_same_key": (dict(features=[("FEAT-034", "Same"), ("FEAT-035", "Candidate")]),
                                   dict(features=[("FEAT-034", "Same"), ("FEAT-036", "Main")]),
                                   "same feature identity"),
            "surrounding_source": (dict(features=[("FEAT-035", "Candidate")], edit=executable),
                                   dict(features=[("FEAT-034", "Main")]),
                                   "changes outside registry entries"),
            "independent_documentation": (
                dict(features=[("FEAT-035", "Candidate")], document_suffix="\nHand-written note.\n"),
                dict(features=[("FEAT-034", "Main")]), "documentation edits"),
        }
        for name, (ours, theirs, reason) in cases.items():
            with self.subTest(name):
                self._restart()
                candidate = self._change(self.worktree, **ours)
                new_base = self._change(self.repo, **theirs)
                result = self._redeliver(candidate, new_base, ["python3", "-c", "pass"])
                self._assert_refused(result, candidate, reason)

    def test_failing_gate_prevents_composed_delivery(self):
        candidate = self._change(
            self.worktree, modules=module_map("agentos/alpha.py", "agentos/beta.py"),
            features=[("FEAT-035", "Candidate")])
        new_base = self._change(
            self.repo, modules=module_map("agentos/alpha.py", "agentos/gamma.py"),
            features=[("FEAT-034", "Main")])
        result = self._redeliver(candidate, new_base,
                                 ["python3", "-c", "raise SystemExit(7)"])
        self.assertEqual(result["disposition"], "canonical_gate_failed", result)
        self.assertEqual(result["canonical_result"]["exit_code"], 7)
        self.assertEqual(result["registry_composition"]["paths"], [MODULES, REGISTRY, DOCUMENT])
        self.assertTrue(result["diff_of_diffs"]["equivalent"])
        self.assertTrue(result["rollback"]["ok"])
        self.assertEqual(git(self.worktree, "rev-parse", "HEAD"), candidate)
        self.assertEqual(git(self.worktree, "status", "--porcelain"), "")

    def test_mixed_unsupported_conflict_remains_refused(self):
        candidate = self._change(
            self.worktree, modules=module_map("agentos/alpha.py", "agentos/beta.py"),
            features=[("FEAT-035", "Candidate")], base_text="candidate\ntwo\nthree\n")
        new_base = self._change(
            self.repo, modules=module_map("agentos/alpha.py", "agentos/gamma.py"),
            features=[("FEAT-034", "Main")], base_text="main\ntwo\nthree\n")
        result = self._redeliver(candidate, new_base, ["python3", "-c", "pass"])
        self._assert_refused(result, candidate)
        self.assertEqual(result["conflicts"], [MODULES, REGISTRY, "base.txt", DOCUMENT])
        self.assertNotIn("registry_composition", result)
        self.assertIsNone(result["canonical_result"]["exit_code"])


class _ResolveOnlyRemote:
    """Real-git redelivery only needs ``resolve_merge_inputs``: a
    ``content_delta`` disposition never reaches push/merge."""

    def __init__(self, base: str) -> None:
        self.base = base

    def resolve_merge_inputs(self, record):
        return {"base": self.base, "head": record.head_commit}


class ServiceRedeliveryObservationIdempotencyTest(NativeGraphCase):
    """Real worktree/git attempts drive the natural exhaustion boundary;
    everything past it is pure observation-path bookkeeping, calling the
    service's ``_mechanical_redelivery`` hundreds of times over an
    unchanged fixture tuple, then over base/PR-state changes, then across
    a simulated restart and a pair of concurrent observers.

    Reuses ``MechanicalRedeliveryTest``'s real-git fixture setup directly
    (not by inheriting it, which would re-run its worktree-manager-only
    tests a second time under this class for no added coverage)."""

    def setUp(self):
        super().setUp()
        MechanicalRedeliveryTest.setUp(self)
        self.addCleanup(MechanicalRedeliveryTest.tearDown, self)
        self.mission = NativeCase.mission(
            self, "mission-redelivery-observation",
            goal="redelivery observation fixture")
        self.run = self.graph.put_node(
            "Run", {"mission": self.mission.id,
                    "allocation": self.allocation.to_dict()},
            {"creator": "test", "mission": self.mission.id})
        self.graph.put_edge(self.mission.id, self.run.id, "executed_as")
        self.advance(self.mission.id, ("APPROVED", "approve"),
                     ("RUNNING", "launch"), ("VERIFYING", "verify_begin"),
                     ("REVIEWING", "review_begin"), ("DRAFT_READY", "delivered"),
                     run_id=self.run.id)

    def _deliver(self, head_commit: str):
        """The native graph binds every observation to the delivered PR's
        exact head, so the PullRequest is seeded once the candidate exists."""
        self.pr = self.graph.put_node(
            "PullRequest",
            {"number": 3, "url": "https://example.test/pr/3",
             "repository": "t/t", "head_commit": head_commit, "head_branch":
             self.allocation.branch_name, "is_draft": True},
            {"creator": "test", "mission": self.mission.id})
        self.graph.put_edge(self.run.id, self.pr.id, "delivered_as")

    def _service(self) -> MissionService:
        service = self.make_service()
        service._worktree_manager = lambda repository_root: self.manager
        self.assertIsInstance(service.access_broker, AccessBroker)
        self.assertIs(service.access_broker.graph, self.graph)
        return service

    def _exhausted_events(self, service):
        return [
            n for n in service.graph.nodes_of_type("Event", limit=1000)
            if n.payload.get("kind") == "mechanical_redelivery.exhausted"]

    def test_hundreds_of_unchanged_observations_then_base_and_state_changes(self):
        candidate = MechanicalRedeliveryTest._candidate(self, same_file=True)
        new_base = MechanicalRedeliveryTest._advance_main(self, same_file=True)
        self._deliver(candidate)
        record = PullRequestRecord(
            number=3, url="https://example.test/pr/3", repository="t/t",
            base_branch="main", head_branch=self.allocation.branch_name,
            head_commit=candidate, is_draft=True)
        remote = _ResolveOnlyRemote(base=new_base)
        service = self._service()
        trigger = {"mergeable": "MERGEABLE", "merge_state_status": "CLEAN"}

        # Two real, git-backed attempts reach the natural exhaustion
        # boundary; each rolls the worktree back to ``candidate``, so
        # calling again reproduces the same disposition deterministically.
        for _ in range(2):
            result = service._mechanical_redelivery(
                self.mission.id, self.run, self.pr, record, remote,
                delegated_by="brian", trigger=trigger, automatic=False)
            self.assertEqual(result["reason"], "content_delta")
            self.assertEqual(git(self.worktree, "rev-parse", "HEAD"), candidate)

        # From here on every call is pure observation: no more worktree
        # touches, since the attempt cap is already reached.
        for _ in range(300):
            result = service._mechanical_redelivery(
                self.mission.id, self.run, self.pr, record, remote,
                delegated_by="brian", trigger=trigger, automatic=False)
            self.assertEqual(result["reason"], "attempts_exhausted")
        self.assertEqual(len(self._exhausted_events(service)), 1)

        # A base movement is a materially different tuple.
        other_base = "f" * 40
        for attempt in (1, 2):
            service.graph.put_node(
                "Receipt", {
                    "effect": "mechanical_redelivery", "run": self.run.id,
                    "attempt": attempt, "reviewed_head": candidate,
                    "new_base": other_base,
                }, {"creator": "test"})
        remote.base = other_base
        for _ in range(50):
            service._mechanical_redelivery(
                self.mission.id, self.run, self.pr, record, remote,
                delegated_by="brian", trigger=trigger, automatic=False)
        self.assertEqual(len(self._exhausted_events(service)), 2)

        # Same base, but the live PR mergeable/state changed underneath.
        changed_trigger = {"mergeable": "CONFLICTING",
                           "merge_state_status": "DIRTY"}
        for _ in range(50):
            service._mechanical_redelivery(
                self.mission.id, self.run, self.pr, record, remote,
                delegated_by="brian", trigger=changed_trigger, automatic=False)
        self.assertEqual(len(self._exhausted_events(service)), 3)

        # Restart: a fresh service instance over the same durable graph
        # must not re-observe the unchanged tuple.
        restarted = self._service()
        for _ in range(50):
            restarted._mechanical_redelivery(
                self.mission.id, self.run, self.pr, record, remote,
                delegated_by="brian", trigger=changed_trigger, automatic=False)
        self.assertEqual(len(self._exhausted_events(restarted)), 3)

        # Two concurrent observers of the identical, unchanged tuple must
        # still record once between them.
        barrier = threading.Barrier(2)

        def observe():
            barrier.wait(timeout=5)
            restarted._mechanical_redelivery(
                self.mission.id, self.run, self.pr, record, remote,
                delegated_by="brian", trigger=changed_trigger, automatic=False)

        threads = [threading.Thread(target=observe) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=5)
        self.assertEqual(len(self._exhausted_events(restarted)), 3)


class NativeRedeliveryAuthorityTest(NativeGraphCase):
    """Native answer authority and durable redelivery recovery, without replay."""

    def setUp(self):
        from tests.test_auto_merge import AutoMergeTest
        AutoMergeTest.setUp(self)

    def _service(self, remote):
        from tests.test_auto_merge import AutoMergeTest
        return AutoMergeTest._service(self, remote)

    def _to_draft_ready(self, service):
        from tests.test_auto_merge import AutoMergeTest
        return AutoMergeTest._to_draft_ready(self, service)

    def recovery(self):
        from tests.test_auto_merge import AutoMergeTest, MechanicalRemote
        remote = MechanicalRemote(self.repo, merge_state="BEHIND")
        service, view = AutoMergeTest._mechanical_ready(self, remote)
        observed = service.observe_draft_ready(view["mission_id"])
        self.assertEqual(observed.get("reason"), "delivery_recovery_requested", observed)
        self.assertIn("decision_id", observed)
        decision = service.graph.require(observed["decision_id"])
        self.assertEqual(decision.payload["delivery_mode"], "recover")
        return remote, service, view, decision

    def attempt(self, service, mission_id):
        from agentos.storage import delivery_attempts
        with service.graph.transaction() as tx:
            return delivery_attempts.latest(tx, mission_id)

    def fence(self, service):
        from agentos.storage.process_registry import fence
        with service.graph.transaction() as tx:
            fence(tx.conn, tx.scope, tx.project, reason="redelivery restart fixture")

    def test_busy_repository_lock_preserves_unanswered_recovery_without_constructing_remote(self):
        from agentos.storage.delivery_execution import resume
        remote, service, view, decision = self.recovery()
        for wait, approver, blocking in ((False, "brian", False), (True, "brian", True),
                                         (False, "fixture-ceremony", True)):
            with self.subTest(wait=wait, approver=approver), \
                    patch.object(service, "CEREMONY_AUTO_ANSWER_ACTOR", "fixture-ceremony"), \
                    patch.object(service, "_repo_merge_lock") as locks, \
                    patch.object(service, "remote_factory") as provider, \
                    patch.object(service, "_worktree_manager") as manager:
                locks.return_value.acquire.return_value = False
                busy = []
                self.assertFalse(resume(service, decision, view["mission_id"], approver=approver,
                                        wait=wait, on_busy=lambda: busy.append("busy")))
                locks.return_value.acquire.assert_called_once_with(blocking=blocking)
                locks.return_value.release.assert_not_called()
                self.assertEqual(busy, ["busy"])
                provider.assert_not_called()
                manager.assert_not_called()
                self.assertIsNone(self.attempt(service, view["mission_id"]))
                self.assertEqual(service.graph.neighbors(decision.id, edge_type="answers", direction="in"), [])
                self.assertEqual(remote.push_calls, 0)

    def test_repository_lock_released_when_remote_construction_fails(self):
        from agentos.storage.delivery_execution import resume
        _, service, view, decision = self.recovery()
        with patch.object(service, "_repo_merge_lock") as locks, \
                patch.object(service, "remote_factory", side_effect=RuntimeError("remote construction failed")):
            with self.assertRaisesRegex(RuntimeError, "remote construction failed"):
                resume(service, decision, view["mission_id"], approver="brian")
        locks.return_value.acquire.assert_called_once_with(blocking=False)
        locks.return_value.release.assert_called_once_with()
        self.assertIsNone(self.attempt(service, view["mission_id"]))
        self.assertEqual(service.graph.neighbors(decision.id, edge_type="answers", direction="in"), [])

    def test_redelivery_settlement_crash_restarts_without_another_push(self):
        from agentos.storage import delivery_attempts, delivery_redelivery
        from agentos.storage.database import StorageError
        from tests.test_auto_merge import ProofManager
        remote, service, view, decision = self.recovery()
        merge = remote.merge_exact_head

        def squash_commit(record, **kwargs):
            return {**merge(record, **kwargs), "sha": "f" * 40}

        remote.merge_exact_head = squash_commit
        with patch.object(service, "_worktree_manager", return_value=ProofManager()), \
                patch.object(delivery_redelivery, "settle", side_effect=RuntimeError("settlement crash")):
            with self.assertRaisesRegex(RuntimeError, "settlement crash"):
                service.answer_decision(decision_id=decision.id, choice="resume", approver="brian")
        claim = self.attempt(service, view["mission_id"])
        self.assertEqual(claim["payload"]["phase"], "issued")
        self.assertEqual(remote.push_calls, 1)
        terminal = service._receipt_for(view["run_id"], "mechanical_redelivery")
        self.assertEqual(terminal.payload["final_disposition"], "merged")
        self.assertTrue(terminal.payload["remote_operation_invoked"])
        self.assertTrue(terminal.payload["local_restore"]["ok"])
        self.assertEqual(terminal.payload["attempt_id"], claim["payload"]["attempt_id"])
        self.assertEqual(terminal.payload["proof_receipt"], claim["payload"]["gate_id"])
        self.fence(service)
        with service.graph.transaction() as tx:
            with self.assertRaisesRegex(StorageError, "storage.delivery_claim_lost"):
                delivery_attempts.held(tx, claim, phase="issued")
        with patch.object(MissionService, "_worktree_manager") as manager:
            restarted = self._service(remote)
            self.assertEqual(restarted.show(view["mission_id"])["state"], "MERGED")
            with patch.object(restarted, "remote_factory") as provider:
                self.assertTrue(delivery_redelivery.resume(
                    restarted, decision, view["mission_id"], approver="brian"))
                self.assertTrue(delivery_redelivery.reconcile(restarted, view["mission_id"]))
        manager.assert_not_called()
        provider.assert_not_called()
        self.assertEqual(remote.push_calls, 1)
        self.assertEqual(remote.merge_calls, 1)
        self.assertEqual(restarted.show(view["mission_id"])["state"], "MERGED")
        self.assertEqual(self.attempt(restarted, view["mission_id"])["payload"]["phase"], "merged")
        self.assertEqual(restarted._receipt_for(view["run_id"], "mechanical_redelivery").id, terminal.id)
        self.assertEqual(len(restarted.graph.neighbors(decision.id, edge_type="answers", direction="in")), 1)

    def test_invalid_approval_refuses_before_manager_or_remote_update(self):
        remote, service, view, decision = self.recovery()
        with patch.object(service, "_delivery_approval", return_value=None), \
                patch.object(service, "_worktree_manager") as manager:
            with self.assertRaisesRegex(Exception, "approval"):
                service.answer_decision(decision_id=decision.id, choice="resume", approver="brian")
        manager.assert_not_called()
        self.assertEqual(remote.push_calls, 0)
        self.assertIsNone(self.attempt(service, view["mission_id"]))

    def test_invalid_verification_attestation_refuses_before_remote_update(self):
        remote, service, view, decision = self.recovery()
        with patch.object(service, "_verification_receipts_valid", return_value=False), \
                patch.object(service, "_worktree_manager") as manager:
            with self.assertRaisesRegex(Exception, "storage.delivery_verification_binding_mismatch"):
                service.answer_decision(decision_id=decision.id, choice="resume", approver="brian")
        manager.assert_not_called()
        self.assertEqual(remote.push_calls, 0)
        self.assertIsNone(self.attempt(service, view["mission_id"]))

    def test_stale_decision_refuses_before_remote_update(self):
        from agentos import approval_binding
        remote, service, view, decision = self.recovery()
        with patch.object(approval_binding, "revalidate", side_effect=RuntimeError("stale decision")), \
                patch.object(service, "_worktree_manager") as manager:
            with self.assertRaisesRegex(RuntimeError, "stale decision"):
                service.answer_decision(decision_id=decision.id, choice="resume", approver="brian")
        manager.assert_not_called()
        self.assertEqual(remote.push_calls, 0)
        self.assertIsNone(self.attempt(service, view["mission_id"]))

    def test_mismatched_decision_digest_refuses_before_remote_update(self):
        from dataclasses import replace
        from agentos.storage.delivery_execution import resume
        remote, service, view, decision = self.recovery()
        with patch.object(service, "_worktree_manager") as manager:
            with self.assertRaisesRegex(Exception, "storage.delivery_decision_binding_mismatch"):
                resume(service, replace(decision, digest="changed"), view["mission_id"], approver="brian")
        manager.assert_not_called()
        self.assertEqual(remote.push_calls, 0)

    def test_changed_remote_head_refuses_before_remote_update(self):
        remote, service, view, decision = self.recovery()
        resolve = remote.resolve_merge_inputs
        with patch.object(remote, "resolve_merge_inputs", side_effect=lambda record: {
                **resolve(record), "candidate": "a" * 40}), \
                patch.object(service, "_worktree_manager") as manager:
            with self.assertRaisesRegex(Exception, "storage.delivery_inputs_changed"):
                service.answer_decision(decision_id=decision.id, choice="resume", approver="brian")
        manager.assert_not_called()
        self.assertEqual(remote.push_calls, 0)
        self.assertIsNone(self.attempt(service, view["mission_id"]))

    def test_changed_reviewed_head_refuses_before_remote_update(self):
        remote, service, view, decision = self.recovery()
        reviews = [node for _, node in service.graph.neighbors(
            view["run_id"], edge_type="reviewed_by", direction="out") if node.type == "Review"]
        replacement = service.graph.put_node("Review", {**reviews[-1].payload, "head_commit": "a" * 40},
                                             {"creator": "test"})
        service.graph.put_edge(view["run_id"], replacement.id, "reviewed_by")
        with patch.object(service, "_worktree_manager") as manager:
            with self.assertRaisesRegex(Exception, "storage.delivery_review_binding_mismatch"):
                service.answer_decision(decision_id=decision.id, choice="resume", approver="brian")
        manager.assert_not_called()
        self.assertEqual(remote.push_calls, 0)

    def test_fenced_issued_claim_cannot_push_or_be_replayed(self):
        from agentos.storage import delivery_attempts, delivery_redelivery
        from tests.test_auto_merge import ProofManager
        remote, service, view, decision = self.recovery()
        issue = delivery_attempts.issue_redelivery

        def issue_then_fence(*args, **kwargs):
            claim = issue(*args, **kwargs)
            self.fence(service)
            return claim

        with patch.object(service, "_worktree_manager", return_value=ProofManager()), \
                patch.object(delivery_attempts, "issue_redelivery", side_effect=issue_then_fence):
            with self.assertRaisesRegex(Exception, "storage.delivery_claim_lost"):
                service.answer_decision(decision_id=decision.id, choice="resume", approver="brian")
        self.assertEqual(remote.push_calls, 0)
        self.assertEqual(remote.merge_calls, 0)
        self.assertEqual(self.attempt(service, view["mission_id"])["payload"]["phase"], "issued")
        restarted = self._service(remote)
        with patch.object(restarted, "_worktree_manager") as manager:
            self.assertFalse(delivery_redelivery.reconcile(restarted, view["mission_id"]))
        manager.assert_not_called()
        self.assertEqual(remote.push_calls, 0)

    def test_lost_reserved_claim_refuses_before_remote_update(self):
        from agentos.storage import delivery_attempts
        from tests.test_auto_merge import ProofManager
        remote, service, view, decision = self.recovery()
        issue = delivery_attempts.issue_redelivery

        def lose_claim(*args, **kwargs):
            delivery_attempts.abort_unissued(args[0], args[1])
            return issue(*args, **kwargs)

        with patch.object(service, "_worktree_manager", return_value=ProofManager()), \
                patch.object(delivery_attempts, "issue_redelivery", side_effect=lose_claim):
            with self.assertRaisesRegex(Exception, "storage.delivery_claim_lost"):
                service.answer_decision(decision_id=decision.id, choice="resume", approver="brian")
        self.assertEqual(remote.push_calls, 0)
        self.assertEqual(remote.merge_calls, 0)
        self.assertEqual(self.attempt(service, view["mission_id"])["payload"]["phase"], "aborted")

    def test_redelivery_requires_mechanical_equivalence_even_with_green_gate(self):
        from tests.test_auto_merge import ProofManager
        remote, service, view, decision = self.recovery()
        manager = ProofManager()
        mechanical = manager.mechanical_redelivery

        def invalid_proof(*args, **kwargs):
            return {**mechanical(*args, **kwargs), "diff_of_diffs": {"equivalent": False}}

        with patch.object(manager, "mechanical_redelivery", side_effect=invalid_proof), \
                patch.object(service, "_worktree_manager", return_value=manager):
            result = service.answer_decision(decision_id=decision.id, choice="resume", approver="brian")
        self.assertEqual(result["state"], "DRAFT_READY")
        self.assertEqual(remote.push_calls, 0)
        terminal = service._receipt_for(view["run_id"], "mechanical_redelivery")
        self.assertEqual(terminal.payload["final_disposition"], "storage.delivery_redelivery_proof_invalid")
        self.assertFalse(terminal.payload["remote_operation_invoked"])
        self.assertEqual(self.attempt(service, view["mission_id"])["payload"]["phase"], "aborted")


if __name__ == "__main__":
    unittest.main()
