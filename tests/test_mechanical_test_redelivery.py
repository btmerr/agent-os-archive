"""Socket-free redelivery proof: disposable Git and stubbed service/cell seams."""

import json
from contextlib import contextmanager
import os
from pathlib import Path
import subprocess
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from agentos.access_broker import AccessBroker
from agentos.merge_grant import MergeGrantAuthority
from agentos.runner.deliver import DeliveryError, GitHubDraftRemote, PullRequestRecord
from agentos.runner.worktrees import WorktreeManager, compose_test_module
from agentos.service import MissionService
from agentos.storage import node_reads


TEST_PATH = "tests/test_shared.py"
BASELINE = "tools/slopcheck_baselines.json"
ORIGINAL = "def test_original():\n    assert 1 == 1\n"
MISSION = ORIGINAL.replace("1 == 1", "2 == 2")
ADDED = "\n\ndef test_from_main():\n    assert True\n"


def git(root, *args):
    return subprocess.run(["git", "-c", "gc.auto=0", "-c", "maintenance.auto=0", *args],
                          cwd=root, capture_output=True, text=True, check=True).stdout.strip()


def commit(root, files):
    for name, content in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    git(root, "add", ".")
    git(root, "-c", "user.name=Fixture", "-c", "user.email=test@example.test",
        "commit", "-qm", "fixture")
    return git(root, "rev-parse", "HEAD")


def baseline(value):
    return json.dumps({"ceilings": {"hotspots": {}, "near_clone_lines": value}}) + "\n"


class MemoryGraph:
    def __init__(self):
        self.lock = threading.RLock()
        self.nodes = []

    def put_node(self, kind, payload, metadata):
        node = SimpleNamespace(id=str(len(self.nodes)), type=kind, payload=payload,
                               provenance=metadata)
        self.nodes.append(node)
        return node

    def select(self, kind, *, payload=None, provenance=None, limit=100, **kwargs):
        """The storage.node_reads.select subset AccessBroker uses: equality, newest first."""
        return [node for node in reversed(self.nodes) if node.type == kind
                and all(node.payload.get(key) == value for key, value in (payload or {}).items())
                and all(node.provenance.get(key) == value
                        for key, value in (provenance or {}).items())][:limit]

    def put_edge(self, source, target, kind):
        return self.put_node("Edge", {"source": source, "target": target, "kind": kind}, {})

    def require(self, node_id):
        return next(node for node in self.nodes if node.id == node_id)

    def get(self, node_id):
        return next((node for node in self.nodes if node.id == node_id), None)

    def iter_type(self, kind):
        return (node for node in self.nodes if node.type == kind)

    @contextmanager
    def transaction(self):
        with self.lock:
            yield self

    def produced_events(self, run_id, *, kind):
        return [node for node in self.nodes if node.type == "Event"
                and node.payload.get("kind") == kind and node.payload.get("run") == run_id]

    def neighbors(self, node_id, **kwargs):
        return [(None, node) for node in self.nodes if node.type == "PullRequest"]


class FixtureRemote(GitHubDraftRemote):
    def __init__(self, fixture):
        super().__init__(fixture.worktree)
        self.fixture = fixture
        self.pushes = []
        self.gates = 0

    def resolve_merge_inputs(self, record):
        current = self._remote_ref("refs/heads/" + record.head_branch)
        if current != record.head_commit:
            raise DeliveryError("merge.head_changed")
        return {"base": self._remote_ref("refs/heads/main"), "candidate": current}

    def _remote_ref(self, ref, **kwargs):
        return git(self.fixture.origin, "rev-parse", ref)

    def prospective_merge_gate(self, record, **kwargs):
        self.gates += 1
        return super().prospective_merge_gate(record, **kwargs)

    def push_mechanical_descendant(self, record, head, **kwargs):
        self.fixture.assertTrue(self.fixture.cell_calls)
        self.fixture.assertTrue(all(c["head_commit"] == head for c in self.fixture.cell_calls))
        result = super().push_mechanical_descendant(record, head, **kwargs)
        self.pushes.append(head)
        return result

    def push_delivery_head(self, record, head):
        super().push_delivery_head(record, head)
        self.pushes.append(head)

    def observe_pull_request(self, record):
        return {"state": "OPEN", "mergeable": "CONFLICTING", "merge_state_status": "DIRTY"}


class MechanicalTestRedelivery(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=os.environ.get("AGENTOS_STATE_ROOT"))
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        state = self.root / "state"
        state.mkdir(mode=0o700)
        self.enterContext(patch.dict(os.environ, {"AGENTOS_STATE_ROOT": str(state)}))
        self.origin, self.repo = self.root / "origin.git", self.root / "repo"
        git(self.root, "init", "--bare", str(self.origin))
        git(self.root, "init", "-b", "main", str(self.repo))
        registry = {"canonical_lanes": [["test_shared", "test_consumer"]],
                    "hermetic_modules": ["test_shared", "test_consumer"]}
        self.base = commit(self.repo, {
            TEST_PATH: getattr(self, "initial_tests", ORIGINAL), BASELINE: baseline(10),
            "tests/test_consumer.py": "from tests.test_shared import test_original\n",
            "tests/gate_manifest.json": json.dumps(registry),
            "tools/test_gate.py": "# fixture registry marker\n",
            "agentos/example.py": "value = 1\n", "docs/example.md": "base\n"})
        git(self.repo, "remote", "add", "origin", str(self.origin))
        git(self.repo, "push", "-u", "origin", "main")
        self.manager = WorktreeManager(repository_root=self.repo, allocation_root=self.root / "worktrees")
        self.allocation = self.manager.allocate(run_id="test", base_commit=self.base,
                                                branch_name="agentos/test-redelivery")
        self.worktree = Path(self.allocation.worktree_path)
        self.manager.test_redelivery_gate = Mock(wraps=self.manager.test_redelivery_gate)
        self.cell_calls, self.cells = [], []
        self.cell_exit, self.cell_hook = 0, None
        self.cell_factory = self.enterContext(patch(
            "agentos.runner.fly_verify.verification_runner", side_effect=self.make_cell))
        self.remote = FixtureRemote(self)

    def branches(self, mission=None, main=None):
        self.candidate = commit(self.worktree, mission or {TEST_PATH: MISSION})
        git(self.worktree, "push", "origin", self.allocation.branch_name)
        self.main = commit(self.repo, main or {TEST_PATH: ORIGINAL + ADDED})
        git(self.repo, "push", "origin", "main")
        self.record = PullRequestRecord(number=1, url="https://example.test/pr/1", repository="t/t",
                                        base_branch="main", head_branch=self.allocation.branch_name,
                                        head_commit=self.candidate, is_draft=True)

    def make_cell(self, **kwargs):
        self.assertIn("operation_factory", kwargs)
        cell = SimpleNamespace(close=Mock())
        self.cells.append(cell)
        def run(**request):
            self.assertEqual(git(request["cwd"], "rev-parse", "HEAD"), request["head_commit"])
            self.assertEqual(request["base_commit"], self.main)
            self.assertEqual(git(request["cwd"], "status", "--porcelain"), "")
            self.cell_calls.append(request)
            if self.cell_hook:
                self.cell_hook(request)
            observation = {**request, "argv": list(request["argv"]), "exit_code": self.cell_exit,
                           "timed_out": False, "stdout_tail": "", "stderr_tail": ""}
            return SimpleNamespace(to_dict=lambda: observation)
        cell.run = run
        return cell

    def service(self):
        # These portable composition tests stub native authority explicitly;
        # postgres_pipeline_restart_proof exercises real reservation ownership.
        self.enterContext(patch("agentos.storage.pipeline_choice_service.RedeliveryVerification", return_value=None))
        self.enterContext(patch("agentos.storage.delivery_main_recovery.observe_quiet_main_locked", return_value=None))
        graph = MemoryGraph()
        select = node_reads.select
        self.enterContext(patch.object(node_reads, "select", lambda target, *args, **kwargs: (
            graph.select(*args, **kwargs) if target is graph else select(target, *args, **kwargs))))
        payload = {"repository": {"slug": "t/t", "base_commit": self.base},
                   "verification_commands": [["python3", "-c", "pass"]],
                   "writable_paths": [TEST_PATH], "network": False}
        self.mission = graph.put_node("Mission", payload, {})
        self.run = graph.put_node("Run", {"allocation": self.allocation.to_dict(),
                                          "run_dir": str(self.root / "run")}, {})
        self.pr = graph.put_node("PullRequest", {"number": 1, "url": self.record.url,
            "repository": "t/t", "head_branch": self.record.head_branch,
            "head_commit": self.candidate}, {})
        service = object.__new__(MissionService)
        service.graph, service.state_root = graph, self.root / "state"
        service.registry = SimpleNamespace(epoch=1)
        service.access_broker = AccessBroker(graph)
        grant = {"active": True, "repos": ["t/t"]}
        service.merge_grants = SimpleNamespace(automatic=Mock(return_value=grant),
                                               current=lambda: grant, covers=MergeGrantAuthority.covers,
                                               attribution=lambda grant: "fixture grant")
        service._worktree_manager = lambda root: self.manager
        service._event = lambda run_id, kind, detail: graph.put_node(
            "Event", {**detail, "run": run_id, "kind": kind}, {})
        service._repo_merge_lock = lambda repo: threading.RLock()
        service._mission_row = lambda mid: {"state": "DRAFT_READY", "run_id": self.run.id}
        service._receipt_for = lambda *args: None
        service._approved_review_head = lambda rid: self.candidate
        service.remote_factory = lambda root: self.remote
        service._delivery_poll_state = lambda *args: (None, None)
        service._record_delivery_poll = lambda *args: None
        service.delivery = SimpleNamespace(_record_pull_request_observation=Mock(),
            _delivery_recovery_decision=Mock(return_value=(SimpleNamespace(id="owner-card"), True)))
        self.subject = service
        return service

    def observe(self):
        with patch.object(MissionService, "_recorded_lane", return_value={"workflow_mode": "guarded"}), patch(
                "agentos.service.delivery_request.redrive", side_effect=lambda service, mid, card, result: result):
            return self.subject.observe_draft_ready(self.mission.id, settlement_only=True)

    def assert_candidate_retained(self):
        self.assertEqual(git(self.worktree, "rev-parse", "HEAD"), self.candidate)
        self.assertEqual(git(self.worktree, "status", "--porcelain"), "")
        self.assertEqual(len(git(self.repo, "worktree", "list", "--porcelain").split("worktree ")) - 1, 2)

    def test_textual_test_and_baseline_conflicts_preserve_both_sides_and_bind_push(self):
        self.branches({TEST_PATH: MISSION, BASELINE: baseline(11)},
                      {TEST_PATH: ORIGINAL + ADDED, BASELINE: baseline(12)})
        service = self.service()
        result = self.observe()
        self.assertTrue(result.get("automatic_action"), [n.payload for n in self.subject.graph.nodes])
        pushed = result["pushed_head"]
        self.assertEqual(git(self.origin, "show", f"{pushed}:{TEST_PATH}"), (MISSION + ADDED).strip())
        self.assertEqual(git(self.origin, "rev-parse", "refs/heads/" + self.record.head_branch), pushed)
        receipt = next(n.payload for n in service.graph.nodes if n.type == "Receipt")
        gate = receipt["prospective_merge_gate"]
        self.assertEqual((receipt["delivered_head"], receipt["base"], receipt["reconciled_head"]),
                         (self.candidate, self.main, pushed))
        self.assertEqual(gate["conflicts"], [TEST_PATH, BASELINE])
        self.assertEqual(gate["verification_head"], pushed)
        self.assertIn("baseline_regeneration", gate)
        self.assertEqual(self.cell_calls[0]["argv"], ["python3", "-c", "pass"])
        self.assertTrue(any("tests.test_consumer" in call["argv"] for call in self.cell_calls), self.cell_calls)
        self.assertEqual(self.remote.pushes, [pushed])
        self.assertTrue(all(cell.close.called for cell in self.cells))
        self.assert_candidate_retained()
        self.assertEqual(self.observe()["decision_id"], "owner-card")
        self.assertEqual(self.manager.test_redelivery_gate.call_count, 1)
        self.assertEqual(self.remote.gates, 0)

    def test_test_conflict_without_baseline_conflict(self):
        self.branches()
        self.service()
        result = self.observe()
        self.assertTrue(result.get("automatic_action"), [n.payload for n in self.subject.graph.nodes])
        self.assertEqual(git(self.repo, "show", f"{result['pushed_head']}:{TEST_PATH}"),
                         (MISSION + ADDED).strip())
        self.assert_candidate_retained()

    def test_clean_test_hunks_with_baseline_conflict_use_check_cell(self):
        fixture = MechanicalTestRedelivery()
        fixture.initial_tests = ORIGINAL + "\n\ndef test_padding():\n" + "    assert True\n" * 10
        fixture.setUp()
        try:
            fixture.branches({TEST_PATH: fixture.initial_tests.replace("1 == 1", "2 == 2"),
                              BASELINE: baseline(11)},
                             {TEST_PATH: fixture.initial_tests + ADDED, BASELINE: baseline(12)})
            fixture.service()
            result = fixture.observe()
            self.assertTrue(result.get("automatic_action"), result)
            self.assertTrue(fixture.cell_calls)
            receipt = next(n.payload for n in fixture.subject.graph.nodes if n.type == "Receipt")
            self.assertEqual(receipt["conflicts"], [BASELINE])
            self.assertIn("def test_from_main", git(fixture.origin, "show", f"{result['pushed_head']}:{TEST_PATH}"))
            fixture.assert_candidate_retained()
        finally:
            fixture.doCleanups()

    def test_rejected_conflicts_keep_owner_card_and_original_candidate(self):
        cases = [
            ({"agentos/example.py": "value = 2\n"}, {"agentos/example.py": "value = 3\n"}),
            ({"docs/example.md": "mission\n"}, {"docs/example.md": "main\n"}),
            ({TEST_PATH: MISSION, "docs/example.md": "mission\n"},
             {TEST_PATH: ORIGINAL + ADDED, "docs/example.md": "main\n"}),
            ({TEST_PATH: MISSION}, {TEST_PATH: ORIGINAL.replace("1 == 1", "3 == 3")}),
            ({TEST_PATH: "def test_original(:\n    pass\n"}, {TEST_PATH: ORIGINAL + ADDED}),
            ({TEST_PATH: MISSION + MISSION}, {TEST_PATH: ORIGINAL + ADDED}),
            ({TEST_PATH: MISSION}, {TEST_PATH: ORIGINAL + "<<<<<<< unresolved\n"}),
        ]
        for mission, main in cases:
            with self.subTest(paths=list(mission), content=mission.get(TEST_PATH)):
                # Each scenario owns a fresh Git graph and attempt history.
                fixture = MechanicalTestRedelivery()
                fixture.setUp()
                try:
                    fixture.branches(mission, main)
                    fixture.service()
                    result = fixture.observe()
                    self.assertEqual(result.get("decision_id"), "owner-card", result)
                    self.assertFalse(fixture.remote.pushes)
                    self.assertFalse(fixture.cell_calls)
                    fixture.assert_candidate_retained()
                finally:
                    fixture.doCleanups()

    def test_clean_competing_test_edits_and_duplicate_additions_keep_owner_card(self):
        long_test = ("def test_original():\n    x = 1\n" + "    assert True\n" * 10 + "    y = 2\n")
        separated = ORIGINAL + "\n\ndef test_padding():\n" + "    assert True\n" * 10
        duplicate = "def test_duplicate():\n    pass\n\n"
        cases = [(long_test, long_test.replace("x = 1", "x = 0"), long_test.replace("y = 2", "y = 3")),
                 (separated, duplicate + separated, separated + "\n" + duplicate)]
        for initial, mission, main in cases:
            with self.subTest(initial=initial):
                fixture = MechanicalTestRedelivery()
                fixture.initial_tests = initial
                fixture.setUp()
                try:
                    fixture.branches({TEST_PATH: mission, BASELINE: baseline(11)},
                                     {TEST_PATH: main, BASELINE: baseline(12)})
                    fixture.service()
                    self.assertEqual(fixture.observe().get("decision_id"), "owner-card")
                    event = fixture.subject.graph.nodes[-1].payload
                    self.assertEqual(event["conflicts"], [BASELINE])
                    self.assertFalse(fixture.remote.pushes)
                    self.assertFalse(fixture.cell_calls)
                    fixture.assert_candidate_retained()
                finally:
                    fixture.doCleanups()

    def test_verification_cannot_dirty_the_composed_candidate(self):
        self.branches()
        self.service()
        def dirty(request):
            if "tests.test_consumer" in request["argv"]:
                self.cell_hook = None
                (request["cwd"] / TEST_PATH).write_text("def test_overwritten(): pass\n")
        self.cell_hook = dirty
        # Dirty the final lane's checkout to exercise the orchestrator's
        # own post-verification cleanliness check.
        self.mission.payload["verification_commands"].append(
            ["python3", "-m", "unittest", "tests.test_consumer"])
        self.assertEqual(self.observe().get("decision_id"), "owner-card")
        self.assertTrue(self.cell_calls)
        self.assertFalse(self.remote.pushes)
        self.assertEqual(self.subject.graph.nodes[-1].payload["disposition"], "verification_changed_candidate")
        self.assert_candidate_retained()

    def test_failed_and_unavailable_verification_never_push(self):
        self.branches()
        self.service()
        self.cell_exit = 7
        result = self.observe()
        self.assertEqual(result.get("decision_id"), "owner-card", result)
        self.assertTrue(self.cell_calls)
        self.assertFalse(self.remote.pushes)
        self.assert_candidate_retained()
        # Re-observation consumes no additional attempt, including after failure.
        self.observe()
        self.assertEqual(self.manager.test_redelivery_gate.call_count, 1)
        self.assertEqual(self.remote.gates, 0)

    def test_unavailable_cell_keeps_recovery_path(self):
        self.branches()
        self.service()
        self.cell_factory.side_effect = RuntimeError("check cell unavailable")
        self.assertEqual(self.observe().get("decision_id"), "owner-card")
        self.assertFalse(self.remote.pushes)
        self.assert_candidate_retained()

    def test_stale_base_and_remote_head_prevent_push(self):
        for changed in ("base", "head"):
            with self.subTest(changed=changed):
                fixture = MechanicalTestRedelivery()
                fixture.setUp()
                try:
                    fixture.branches()
                    fixture.service()
                    def move(request):
                        fixture.cell_hook = None
                        if changed == "base":
                            commit(fixture.repo, {"new.txt": "main advanced\n"})
                            git(fixture.repo, "push", "origin", "main")
                        else:
                            next_head = commit(fixture.worktree, {"new.txt": "remote advanced\n"})
                            git(fixture.worktree, "push", "origin", fixture.record.head_branch)
                            git(fixture.worktree, "reset", "--hard", fixture.candidate)
                            self.assertNotEqual(next_head, fixture.candidate)
                    fixture.cell_hook = move
                    self.assertEqual(fixture.observe().get("decision_id"), "owner-card")
                    self.assertFalse(fixture.remote.pushes)
                    self.assertTrue(fixture.cell_calls)
                    fixture.assert_candidate_retained()
                finally:
                    fixture.doCleanups()

    def test_baseline_only_redelivery_remains_bounded(self):
        self.branches({BASELINE: baseline(11)}, {BASELINE: baseline(12)})
        self.service()
        first = self.observe()
        self.assertTrue(first.get("automatic_action"), first)
        self.assertFalse(self.cell_calls)
        self.assertEqual(self.observe().get("decision_id"), "owner-card")
        self.assertEqual(len(self.remote.pushes), 1)
        self.assertEqual(self.remote.gates, 1)
        self.assert_candidate_retained()


class HunkCompositionTest(unittest.TestCase):
    def test_independent_methods_and_same_boundary_test_additions(self):
        base = "class Tests:\n    def test_a(self):\n        assert True\n"
        left = base.replace("assert True", "assert 2 == 2")
        right = base + "\n    def test_b(self):\n        pass\n"
        self.assertEqual(compose_test_module(base, left, right),
                         left + "\n    def test_b(self):\n        pass\n")
        self.assertIn("def test_left", compose_test_module(ORIGINAL,
            ORIGINAL + "\ndef test_left():\n    pass\n", ORIGINAL + ADDED))

    def test_same_test_disjoint_hunks_and_duplicate_names_are_rejected(self):
        base = "def test_a():\n    x = 1\n    y = 2\n    assert x < y\n"
        with self.assertRaisesRegex(ValueError, "competing"):
            compose_test_module(base, base.replace("x = 1", "x = 0"), base.replace("y = 2", "y = 3"))
        for duplicate in (ORIGINAL + ORIGINAL,
                          "class Tests:\n    def test_a(self): pass\n    def test_a(self): pass\n"):
            with self.assertRaisesRegex(ValueError, "duplicate"):
                compose_test_module(ORIGINAL, duplicate, ORIGINAL)


if __name__ == "__main__":
    unittest.main()
