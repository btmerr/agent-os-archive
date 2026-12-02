"""Dependent Program children start on a private candidate of their dependencies' heads (roadmap E12)."""

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_program_admission as fixtures
from factories import NativeGraphCase
from tests.native_case import refuse_sqlite_graph

from agentos import program_candidates as candidates
from agentos.manifest import generate_manifest
from agentos.program_contract import record_program_revision
from agentos.runner.worktrees import WorktreeManager
from agentos.storage import service_launch


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


class ProgramCandidateCase(NativeGraphCase):
    """A disposable Git repository whose children a, b and c deliver heads off one approved base."""

    def setUp(self):
        super().setUp()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.git("init", "-b", "main")
        (self.repo / "shared.txt").write_text("original\n")
        self.base = self.commit("approved base")
        self.manager = WorktreeManager(repository_root=self.repo, allocation_root=self.root / "allocations")
        self.parent = self.graph.put_node("Idea", {"text": "ship the feature"}, {"creator": "owner"})
        self.children = {name: fixtures.approved_child(
            self.graph, name, self.repo, mission=self.mission(
                name, goal=f"part {name}", payload={"repository": {"root": str(self.repo)}}))
            for name in ("a", "b", "c")}

    def git(self, *args, cwd=None):
        result = WorktreeManager._run_git(cwd or self.repo, "-c", "user.name=Fixture",
                                          "-c", "user.email=fixture@local", *args)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def commit(self, message, cwd=None):
        self.git("add", ".", cwd=cwd)
        self.git("commit", "-m", message, cwd=cwd)
        return self.git("rev-parse", "HEAD", cwd=cwd)

    def deliver(self, name, files, minute):
        """Commit ``files`` off the base, on no branch, and record it as the child's delivered head."""
        self.git("checkout", "--detach", self.base)
        for path, text in files.items():
            (self.repo / path).parent.mkdir(parents=True, exist_ok=True)
            (self.repo / path).write_text(text)
        head = self.commit(f"{name} delivers")
        self.git("checkout", "main")
        fixtures.child_run(self.graph, self.mid(name), minute, head)
        return head

    def mid(self, name):
        return self.children[name]["mission"].id

    def record(self, dependencies):
        return record_program_revision(self.graph, fixtures.program_contract(
            self.parent, self.children, dependencies, self.repo))

    def candidate(self, name):
        return candidates.child_candidate(self.graph, self.mid(name), base=self.base, manager=lambda: self.manager)

    def ancestor(self, older, newer):
        return WorktreeManager._run_git(self.repo, "merge-base", "--is-ancestor", older, newer).returncode == 0

    def refused(self, name):
        with self.assertRaises(candidates.ProgramCandidateRefused) as caught:
            self.candidate(name)
        return caught.exception.reason


class ChildCandidateTest(ProgramCandidateCase):
    def test_dependent_child_starts_on_a_private_pinned_candidate(self):
        self.record({"b": ["a"]})
        head = self.deliver("a", {"a.txt": "from a\n"}, 1)
        branches = self.git("for-each-ref", "--format=%(refname)", "refs/heads")
        manifest = self.candidate("b")
        candidate = manifest["candidate"]
        self.assertEqual((manifest["program"], manifest["child"], manifest["base"]),
                         ("program-one", self.mid("b"), self.base))
        self.assertEqual(manifest["dependency_heads"], [{"mission_id": self.mid("a"), "head": head}])
        self.assertTrue(self.ancestor(head, candidate))
        self.assertTrue(self.ancestor(self.base, candidate))
        self.assertTrue(manifest["ref"].startswith(f"refs/agentos/program/program-one/{self.mid('b')}/"))
        self.assertEqual(self.git("rev-parse", manifest["ref"]), candidate)
        self.assertEqual(self.git("for-each-ref", "--format=%(refname)", "refs/heads"), branches)
        self.assertEqual(self.git("for-each-ref", "--format=%(refname)", "--contains", candidate, "refs/heads"), "")
        self.assertEqual(self.candidate("b"), manifest)
        self.assertEqual(len(self.git("worktree", "list", "--porcelain").split("worktree ")), 2)

    def test_transitive_dependencies_merge_in_integration_order(self):
        self.record({"b": ["a"], "c": ["b"]})
        first = self.deliver("a", {"a.txt": "from a\n"}, 1)
        second = self.deliver("b", {"b.txt": "from b\n"}, 2)
        manifest = self.candidate("c")
        self.assertEqual([row["head"] for row in manifest["dependency_heads"]], [first, second])
        for head in (first, second, self.base):
            self.assertTrue(self.ancestor(head, manifest["candidate"]))

    def test_a_new_delivered_head_composes_a_new_candidate(self):
        self.record({"b": ["a"]})
        self.deliver("a", {"a.txt": "from a\n"}, 1)
        before = self.candidate("b")
        later = self.deliver("a", {"a.txt": "from a, again\n"}, 2)
        after = self.candidate("b")
        self.assertNotEqual(after["ref"], before["ref"])
        self.assertTrue(self.ancestor(later, after["candidate"]))

    def test_worktree_and_change_manifest_name_the_candidate(self):
        self.record({"b": ["a"]})
        self.deliver("a", {"a.txt": "from a\n"}, 1)
        candidate = self.candidate("b")["candidate"]
        allocation = self.manager.allocate(run_id="01childrun", base_commit=candidate, branch_name="agentos/01childrun")
        self.assertEqual(allocation.base_commit, candidate)
        worktree = Path(allocation.worktree_path)
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=worktree), candidate)
        (worktree / "b.txt").write_text("child work\n")
        head = self.commit("child work", cwd=worktree)
        changed = generate_manifest(worktree, allocation.base_commit, head)
        self.assertEqual(changed.base_commit, candidate)
        self.assertEqual(changed.to_dict()["base_commit"], candidate)
        self.assertEqual([entry["new_path"] for entry in changed.to_dict()["entries"]], ["b.txt"])

    def test_independent_children_and_unproposed_missions_keep_the_approved_base(self):
        self.record({"b": ["a"]})
        loose = self.graph.put_node("Mission", {"goal": "alone"}, {"creator": "owner"})
        untouched = lambda: self.fail("no manager is opened without a candidate")
        for mission_id in (self.mid("a"), self.mid("c"), loose.id):
            self.assertIsNone(candidates.child_candidate(self.graph, mission_id, base=self.base, manager=untouched))
            service = SimpleNamespace(graph=self.graph, _worktree_manager=lambda root: untouched())
            self.assertEqual(candidates.launch_candidate(
                service, mission_id, {"root": str(self.repo), "base_commit": self.base}), (None, None))

    def test_missing_head_refuses_and_queues_the_child(self):
        self.record({"b": ["a"]})
        fixtures.child_run(self.graph, self.mid("a"), 1)  # a headless Run delivered nothing
        self.assertEqual(self.refused("b"), f"program_candidate.missing_head:{self.mid('a')}")
        fixtures.child_run(self.graph, self.mid("a"), 2, "f" * 40)  # a head this repository does not hold
        self.assertEqual(self.refused("b"), f"program_candidate.missing_head:{self.mid('a')}")
        service = SimpleNamespace(graph=self.graph, _worktree_manager=lambda root: self.manager)
        manifest, blocker = candidates.launch_candidate(service, self.mid("b"),
                                                        {"root": str(self.repo), "base_commit": self.base})
        self.assertIsNone(manifest)
        self.assertTrue(blocker.startswith("queued: "))
        self.assertIn(f"program_candidate.missing_head:{self.mid('a')}", blocker)

    def test_conflicting_dependency_heads_refuse_without_a_pin(self):
        self.record({"c": ["a", "b"]})
        self.deliver("a", {"shared.txt": "a's version\n"}, 1)
        self.deliver("b", {"shared.txt": "b's version\n"}, 2)
        self.assertEqual(self.refused("c"), "program_candidate.textual_conflicts:shared.txt")
        self.assertEqual(self.git("for-each-ref", "refs/agentos/program"), "")
        self.assertEqual(len(self.git("worktree", "list", "--porcelain").split("worktree ")), 2)
        service = SimpleNamespace(graph=self.graph, _worktree_manager=lambda root: self.manager)
        _manifest, blocker = candidates.launch_candidate(service, self.mid("c"),
                                                         {"root": str(self.repo), "base_commit": self.base})
        self.assertIn("program_candidate.textual_conflicts:shared.txt", blocker)


class CombinedCandidateTest(ProgramCandidateCase):
    """One pinned candidate of every child's latest delivered head, inside owner authority."""

    def combined(self, revision):
        return candidates.combined_candidate(self.graph, revision.node_id, base=self.base,
                                             manager=lambda: self.manager)

    def combined_refs(self):
        return self.git("for-each-ref", "--format=%(refname)", "refs/agentos/program-combined")

    def refused_combined(self, revision):
        with self.assertRaises(candidates.ProgramCandidateRefused) as caught:
            self.combined(revision)
        self.assertEqual(self.combined_refs(), "")
        self.assertEqual(len(self.git("worktree", "list", "--porcelain").split("worktree ")), 2)
        return caught.exception.reason

    def test_every_delivered_head_composes_one_pinned_combined_candidate(self):
        revision = self.record({"b": ["a"]})
        heads = {name: self.deliver(name, {f"src/{name}/work.txt": f"from {name}\n"}, minute)
                 for minute, name in enumerate(("c", "a", "b"), start=1)}
        branches = self.git("for-each-ref", "--format=%(refname)", "refs/heads")
        manifest = self.combined(revision)
        commit = manifest["commit"]
        order = revision.contract.to_dict()["integration_order"]
        self.assertEqual((manifest["revision"], manifest["program"], manifest["base"]),
                         (revision.node_id, "program-one", self.base))
        by_mission = {self.mid(name): head for name, head in heads.items()}
        self.assertEqual(manifest["child_heads"],
                         [{"mission_id": mission_id, "head": by_mission[mission_id]} for mission_id in order])
        self.assertEqual(manifest["changed_paths"], ["src/a/work.txt", "src/b/work.txt", "src/c/work.txt"])
        for head in (*heads.values(), self.base):
            self.assertTrue(self.ancestor(head, commit))
        self.assertEqual(manifest["ref"], f"refs/agentos/program-combined/program-one/{manifest['digest'][7:]}")
        self.assertEqual(self.combined_refs(), manifest["ref"])
        self.assertEqual(self.git("rev-parse", manifest["ref"]), commit)
        self.assertEqual(self.git("for-each-ref", "--format=%(refname)", "refs/heads"), branches)
        self.assertEqual(self.git("for-each-ref", "--format=%(refname)", "--contains", commit, "refs/heads"), "")
        self.assertEqual(len(self.git("worktree", "list", "--porcelain").split("worktree ")), 2)

    def test_identical_inputs_reuse_the_pin_and_a_new_head_composes_anew(self):
        revision = self.record({})
        for minute, name in enumerate(("a", "b", "c"), start=1):
            self.deliver(name, {f"src/{name}/work.txt": f"from {name}\n"}, minute)
        before = self.combined(revision)
        self.assertEqual(self.combined(revision), before)
        later = self.deliver("b", {"src/b/work.txt": "from b, again\n"}, 4)
        after = self.combined(revision)
        self.assertNotEqual(after["digest"], before["digest"])
        self.assertNotEqual(after["commit"], before["commit"])
        self.assertNotEqual(after["ref"], before["ref"])
        self.assertTrue(self.ancestor(later, after["commit"]))
        self.assertIn({"mission_id": self.mid("b"), "head": later}, after["child_heads"])
        self.assertEqual(sorted(self.combined_refs().splitlines()), sorted([before["ref"], after["ref"]]))

    def test_a_child_without_a_delivered_head_refuses_without_a_pin(self):
        revision = self.record({})
        self.deliver("a", {"src/a/work.txt": "from a\n"}, 1)
        self.deliver("c", {"src/c/work.txt": "from c\n"}, 2)
        fixtures.child_run(self.graph, self.mid("b"), 3)  # a headless Run delivered nothing
        self.assertEqual(self.refused_combined(revision), f"program_combined.missing_head:{self.mid('b')}")
        fixtures.child_run(self.graph, self.mid("b"), 4, "f" * 40)  # a head this repository does not hold
        self.assertEqual(self.refused_combined(revision), f"program_combined.missing_head:{self.mid('b')}")

    def test_heads_editing_the_same_lines_refuse_without_a_pin(self):
        revision = self.record({})
        self.deliver("a", {"src/shared.txt": "a's version\n"}, 1)
        self.deliver("b", {"src/shared.txt": "b's version\n"}, 2)
        self.deliver("c", {"src/c/work.txt": "from c\n"}, 3)
        self.assertEqual(self.refused_combined(revision), "program_combined.textual_conflicts:src/shared.txt")

    def test_a_change_outside_owner_authority_refuses_without_a_pin(self):
        revision = self.record({})
        self.deliver("a", {"src/a/work.txt": "from a\n"}, 1)
        self.deliver("b", {"shared.txt": "b's version\n"}, 2)
        self.deliver("c", {"src/c/work.txt": "from c\n"}, 3)
        self.assertEqual(self.refused_combined(revision), "program_combined.authority_overrun:shared.txt")


class LaunchGraph:
    """Delegate to the native graph, including the transaction surface used for host binding."""

    def __init__(self, graph):
        self._graph = graph

    def __getattr__(self, name):
        return getattr(self._graph, name)


class LaunchPathTest(ProgramCandidateCase):
    """agentos/storage/service_launch.py start() with its native collaborators doubled."""

    def setUp(self):
        super().setUp()
        self.record({"b": ["a"]})
        self.head = self.deliver("a", {"a.txt": "from a\n"}, 1)
        self.calls = {}
        controller = SimpleNamespace(canonical_repository_identity=lambda repository: "owner/repo",
                                     _engine_slot_cap=lambda engine, record_degradation=False: 1,
                                     _repo_slot_cap=lambda repository, identity=None: 1)
        self.service = SimpleNamespace(
            graph=LaunchGraph(self.graph), _admission_controller=lambda: controller,
            _worktree_manager=lambda root: self.manager, remote_transport=SimpleNamespace(run=None),
            _remote_canary_bindings={}, _remote_selection_identities={}, _remote_parking={},
            _observe=lambda mission_id, state, **kwargs: self.calls.setdefault("observed", kwargs),
            _enter_queue=lambda mission_id, payload, notify: self.calls.setdefault("queued", payload),
            show=lambda mission_id: {"id": mission_id})
        self.bound = SimpleNamespace(
            _worktree_manager=lambda root: self.manager, _leave_queue=lambda mission_id: None,
            _executor_prompt_with_ref=lambda payload, branch: ("prompt", {"ref": "prompt"}),
            _launch_engine=lambda **kwargs: self.calls.setdefault("local", kwargs) and SimpleNamespace(id="run"),
            _launch_remote_engine=lambda **kwargs: self.calls.setdefault("remote", kwargs) and SimpleNamespace(id="run"),
            _event=lambda *args: None)

    def start(self, name, *, host=None):
        payload = {"engine": "codex", "repository": {"root": str(self.repo), "base_commit": self.base,
                                                     "base_branch": "main"}}

        class Worker:
            def __init__(worker, graph, *, host, launch, capacity_store):
                worker.graph, worker.launch = graph, launch

            def run(worker, mission_id, **kwargs):
                worker.launch(worker.graph, {"run_id": "01m6childrun0000aaaa", "reservation_id": "reservation"})

        with mock.patch.object(service_launch, "select_host", return_value=(host, None)), \
                mock.patch.object(service_launch, "host_binding", return_value={"host_id": "host"}), \
                mock.patch.object(service_launch, "DispatchWorker", Worker), \
                mock.patch.object(service_launch, "bound_service", return_value=self.bound), \
                mock.patch.object(service_launch, "close_bound_service"), \
                mock.patch.object(service_launch.gate_reissue, "prepare_start", side_effect=lambda b, m, a: (a, None)), \
                mock.patch.object(service_launch.gate_reissue, "prepare_remote_start", return_value=(None, None)), \
                mock.patch("agentos.program_admission.launch_blocker", return_value=None):
            service_launch.start(self.service, mock.MagicMock(), mission_id=self.mid(name), payload=payload,
                                 cursor=SimpleNamespace(version=1),
                                 assessment=SimpleNamespace(fingerprint="assessment"))
        return payload

    def test_local_launch_allocates_on_the_candidate_and_records_it(self):
        self.start("b")
        launched = self.calls["local"]
        manifest = launched["run_extra"]["program_candidate"]
        self.assertEqual(launched["allocation"].base_commit, manifest["candidate"])
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=Path(launched["allocation"].worktree_path)),
                         manifest["candidate"])
        self.assertTrue(self.ancestor(self.head, manifest["candidate"]))

    def test_remote_launch_gets_the_candidate_as_repository_base_commit(self):
        host = SimpleNamespace(name="worker", engine_slot_cap=lambda engine: 1, repository_path="/srv/repo")
        payload = self.start("b", host=host)
        launched = self.calls["remote"]
        manifest = launched["run_extra"]["program_candidate"]
        self.assertEqual(launched["payload"]["repository"]["base_commit"], manifest["candidate"])
        self.assertEqual(payload["repository"]["base_commit"], self.base)

    def test_child_without_dependencies_launches_on_the_approved_base(self):
        self.start("a")
        launched = self.calls["local"]
        self.assertEqual(launched["allocation"].base_commit, self.base)
        self.assertNotIn("program_candidate", launched["run_extra"])

    def test_refusal_is_the_queue_blocker(self):
        self.record({"c": ["a", "b"]})
        self.deliver("b", {"a.txt": "b's version\n"}, 2)
        self.start("c")
        self.assertNotIn("local", self.calls)
        self.assertIn("program_candidate.textual_conflicts:a.txt", self.calls["observed"]["blocked"])
        self.assertIn("queued", self.calls)


if __name__ == "__main__":
    unittest.main()
