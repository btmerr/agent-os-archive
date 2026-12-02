"""Program children launch only when their dependencies end (roadmap E12, first slice)."""

import sys
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

from factories import NativeGraphCase

from agentos import program_admission as admission
from agentos.brain_continuity import canonical_digest
from agentos.ids import ulid
from agentos.program_contract import ProgramContractError, record_program_revision
from agentos.storage.project_graph import ProjectGraph
from tests.native_case import refuse_sqlite_graph

DELIVERED = (("APPROVED", "approve"), ("RUNNING", "launch"), ("VERIFYING", "verify_begin"),
             ("REVIEWING", "review_begin"), ("DRAFT_READY", "delivered"))


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


def authority():
    return {"writable_paths": ["src"], "network": False, "credentials": [], "external_mutations": []}


def approved_child(graph, name, root, mission=None):
    """A Mission with its approval Decision and Answer, as a Program child needs."""
    mission = mission or graph.put_node("Mission", {"goal": f"part {name}", "repository": {"root": str(root)}},
                                        {"creator": "owner"})
    decision = graph.put_node("Decision", {"mission_id": mission.id}, {"creator": "agentos"})
    answer = graph.put_node("Answer", {"choice": "approve"}, {"creator": "owner"})
    graph.put_edge(decision.id, mission.id, "decides")
    graph.put_edge(answer.id, decision.id, "answers")
    return {"mission": mission, "decision": decision, "answer": answer}


def program_contract(parent, children, dependencies, root):
    bound = {"version": "mission-obligations.v1", "obligations": []}
    obligation = {**bound, "digest": canonical_digest(bound)}
    rows = [{
        "mission_id": row["mission"].id, "mission_digest": row["mission"].digest,
        "approval_reference": {"decision_id": row["decision"].id, "decision_digest": row["decision"].digest,
                               "answer_id": row["answer"].id, "answer_digest": row["answer"].digest},
        "authority": {**authority(), "writable_paths": [f"src/{name}"]}, "conditions": [], "parallel_safe_with": [],
        "dependencies": [children[other]["mission"].id for other in dependencies.get(name, ())],
    } for name, row in sorted(children.items())]
    return {"schema_version": "program-contract.v1", "program_id": "program-one",
            "parent_outcome": {"node_id": parent.id, "digest": parent.digest},
            "repository": {"identity": "owner/repo", "root": str(root),
                           "base_strategy": {"strategy": "fixed", "branch": "main", "commit": "a" * 40}},
            "shared_obligation_contract": obligation, "shared_obligation_digest": obligation["digest"],
            "children": rows, "integration_order": [child["mission_id"] for child in rows],
            "final_proof_requirements": ["focused-tests"], "owner_authority": authority()}


@contextmanager
def _created_at(stamp):
    """Pin the creation time on both the SQLite and the native graph."""
    with mock.patch("agentos.graph.utc_now", return_value=stamp), \
            mock.patch("agentos.storage.graph.utc_now", return_value=stamp):
        yield


def child_run(graph, mission_id, minute, head=None, *, pull_request=False):
    """Record deterministic creation times for Run and optional delivery facts."""
    payload = {"mission_id": mission_id, "state": "DRAFT_READY"}
    if head and not pull_request:
        payload["candidate_head"] = head
    with _created_at(f"2026-10-01T00:{minute:02d}:00Z"):
        run = graph.put_node("Run", payload, {"creator": "agentos"})
        graph.put_edge(mission_id, run.id, "executed_as")
    if pull_request:
        with _created_at(f"2026-10-01T00:{minute:02d}:30Z"):
            pr = graph.put_node("PullRequest", {"head_commit": head}, {"creator": "agentos"})
            graph.put_edge(run.id, pr.id, "delivered_as")
    return run


def graph_totals(case):
    """This workspace's native node and edge totals and journal position."""
    return case.admin.execute(
        "SELECT (SELECT COUNT(*) FROM agentos.graph_nodes WHERE workspace_id=%s), "
        "(SELECT COUNT(*) FROM agentos.graph_edges WHERE workspace_id=%s), "
        "(SELECT position FROM agentos.journal_heads WHERE workspace_id=%s)",
        (case.scope.workspace,) * 3).fetchone()


class ProgramAdmissionTest(NativeGraphCase):
    def setUp(self):
        super().setUp()
        self.parent = self.graph.put_node("Idea", {"text": "ship the feature"}, {"creator": "owner"})
        self.children = {name: self.approved_child(name) for name in ("a", "b", "c")}

    def approved_child(self, name):
        mission = self.mission(ulid(), goal=f"part {name}", payload={"repository": {"root": str(self.root)}})
        return approved_child(self.graph, name, self.root, mission=mission)

    def contract(self, dependencies):
        return program_contract(self.parent, self.children, dependencies, self.root)

    def mid(self, name):
        return self.children[name]["mission"].id

    def blocker(self, name, states):
        return admission.launch_blocker(self.graph, self.mid(name),
                                        state_of=lambda mission_id: states.get(mission_id, "APPROVED"))

    def graph_totals(self):
        return graph_totals(self)

    def test_a_mission_outside_any_program_is_unaffected(self):
        loose = self.mission(ulid(), goal="alone")
        self.assertIsNone(admission.launch_blocker(self.graph, loose.id))

    def test_a_dependent_waits_while_independent_branches_launch(self):
        record_program_revision(self.graph, self.contract({"b": ["a"]}))
        self.assertIsNone(self.blocker("a", {}))
        self.assertIsNone(self.blocker("c", {}))
        waiting = self.blocker("b", {})
        self.assertIn("child is pending", waiting)
        self.assertIn(self.mid("a"), waiting)
        failed = {self.mid("a"): "FAILED"}
        self.assertIn("child is blocked", self.blocker("b", failed))
        self.assertIsNone(self.blocker("c", failed))
        self.assertIsNone(self.blocker("b", {self.mid("a"): "DRAFT_READY"}))
        self.assertIsNone(self.blocker("b", {self.mid("a"): "MERGED"}))

    def test_canonical_mission_state_is_the_default_source(self):
        record_program_revision(self.graph, self.contract({"b": ["a"]}))
        self.advance(self.mid("a"), ("APPROVED", "approve"), ("RUNNING", "launch"))
        self.assertIn("waiting on", admission.launch_blocker(self.graph, self.mid("b")))

    def test_a_superseding_revision_replaces_the_dependency(self):
        first = record_program_revision(self.graph, self.contract({"b": ["a"]}))
        record_program_revision(self.graph, self.contract({}), supersedes_revision_id=first.node["id"])
        self.assertEqual(len(admission.current_revisions(self.graph, self.mid("b"))), 1)
        self.assertIsNone(self.blocker("b", {self.mid("a"): "FAILED"}))

    def test_a_revision_that_no_longer_verifies_blocks_its_children(self):
        record_program_revision(self.graph, self.contract({}))
        with mock.patch.object(admission, "reload_program_revision",
                               side_effect=ProgramContractError("program_contract.revision_node_digest_invalid")):
            self.assertIn("does not verify", self.blocker("c", {}))

    def test_changed_candidate_invalidates_dependents_durably_without_writes(self):
        for name in ("d", "e", "f"):
            self.children[name] = self.approved_child(name)
        revision = record_program_revision(self.graph, self.contract({"b": ["a"], "c": ["b"], "e": ["c"]}))
        revision_id = revision.node["id"]
        for minute, name in enumerate(("a", "b", "c", "d"), start=1):
            self.advance(self.mid(name), *DELIVERED)
            child_run(self.graph, self.mid(name), minute, f"{name}-first")
        for name in ("e", "f"):
            self.advance(self.mid(name), ("APPROVED", "approve"))
        before = admission.project(self.graph, revision_id)
        child_run(self.graph, self.mid("a"), 5, "a-second", pull_request=True)
        *counts, writes = self.graph_totals()
        first = admission.project(self.graph, revision_id)
        self.assertEqual(first, admission.project(self.graph, revision_id))
        rows = {row["identity"]: row for row in first["children"]}
        old_rows = {row["identity"]: row for row in before["children"]}
        for name in ("b", "c"):
            self.assertEqual(rows[self.mid(name)]["state"], "invalidated")
            self.assertTrue(rows[self.mid(name)]["invalidated"])
        for name in ("a", "d", "f"):
            self.assertEqual(rows[self.mid(name)]["state"], old_rows[self.mid(name)]["state"])
            self.assertFalse(rows[self.mid(name)]["invalidated"])
        reason = admission.launch_blocker(self.graph, self.mid("e"))
        self.assertIn(self.mid("c"), reason)
        self.assertEqual(rows[self.mid("e")]["pending_reasons"][0]["dependency_state"], "invalidated")
        self.assertIsNone(admission.launch_blocker(self.graph, self.mid("f")))
        totals = self.graph_totals()
        self.assertEqual(tuple(counts), tuple(totals[:2]))
        self.assertEqual(totals[2], writes)
        reopened = ProjectGraph(self.database, self.scope, self.project)
        self.addCleanup(reopened.close)
        self.assertEqual(first, admission.project(reopened, revision_id))
        self.assertEqual(reason, admission.launch_blocker(reopened, self.mid("e")))
        self.assertIsNone(admission.launch_blocker(reopened, self.mid("f")))

    def test_history_reads_run_heads_and_pull_request_fallback_in_creation_order(self):
        first = child_run(self.graph, self.mid("a"), 2, "run-head")
        second = child_run(self.graph, self.mid("a"), 1, "pr-head", pull_request=True)
        child_run(self.graph, self.mid("a"), 3)
        # Unrelated artifacts and a conflicting PR on a Run with a head do not replace it.
        pr = self.graph.put_node("PullRequest", {"head_commit": "ignored"}, {"creator": "agentos"})
        self.graph.put_edge(first.id, pr.id, "delivered_as")
        history = admission.mission_history(self.graph, self.mid("a"))
        self.assertEqual([row.get("candidate_head") for row in history],
                         [None, "pr-head", "run-head", None])
        self.assertEqual(history[0]["id"], second.id)


if __name__ == "__main__":
    unittest.main()
