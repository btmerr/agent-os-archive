"""Shared queue-groom matching and recurring retirement regressions."""

from __future__ import annotations

import importlib.util
import io
import json
import os
from pathlib import Path
import shlex
import subprocess
import tempfile
import time
import unittest
from types import SimpleNamespace
from contextlib import redirect_stdout
from unittest import mock

from agentos.graph import NODE_TYPES
from agentos import policy as policy_mod
from agentos import queue_groom
from agentos.storage import groom_auto_retire, groom_reads
from agentos.storage import queue_groom as groom_bookkeeping
from agentos.storage.blobs import BlobStore
from agentos.storage.database import StorageError
from agentos.storage.jobs import JobStore
from tests.factories import NativeGraphCase
from tests.native_case import refuse_sqlite_graph


ROOT = Path(__file__).resolve().parents[1]
#: What the shared matcher observes (agentos.queue_groom.groom_report).
MATCHED_NODE_TYPES = ("Idea", "Conversation", "Mission", "Run", "Receipt", "PullRequest")
MATCHED_EDGE_TYPES = ("supersedes", "derived_from", "proposes", "executed_as", "delivered_as", "receipt_of")


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


def _raw_root_identity(root: str) -> str:
    """A resolver that reproduces pre-flip raw-string-equality scoping."""
    return root


def load_fastlane():
    spec = importlib.util.spec_from_file_location(
        "queue_groom_fastlane", ROOT / "tools/fastlane.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader
    spec.loader.exec_module(module)
    return module



class RepositoryIdentityFailClosedTest(unittest.TestCase):
    """Identity-resolution failures key manual-only and never auto-act
    (reviewer blocker)."""

    def test_resolution_failure_keys_manual_only(self):
        from agentos import queue_groom as qg
        import json as _json

        def boom(_root):
            raise RuntimeError("identity unavailable")

        key = qg._repository_key({"repository_root": "/some/root"}, boom)
        self.assertEqual(_json.loads(key), [False, "/some/root"])
        self.assertFalse(qg._key_resolved(key))
        ok = qg._repository_key(
            {"repository_root": "/some/root"}, lambda r: "github.com/x/y")
        self.assertTrue(qg._key_resolved(ok))
        self.assertFalse(qg._key_resolved(
            qg._repository_key({"repository_root": ""}, lambda r: "id")))
        self.assertFalse(qg._key_resolved("not json"))


    def test_forked_heads_with_unresolved_identity_defer(self):
        """Duplicate-head collapse is automatic mutation: unresolved
        repository identity defers every head to manual (reviewer blocker,
        round 2)."""
        from agentos import queue_groom as qg

        def boom(_root):
            raise RuntimeError("identity unavailable")

        pass_data = {
            "nodes": {
                "A": {"type": "Idea", "created_at": "2026-01-01",
                      "payload": {"text": "Same first line", "status": "queued",
                                  "repository_root": "/same"}},
                "B": {"type": "Idea", "created_at": "2026-01-02",
                      "payload": {"text": "Same first line", "status": "queued",
                                  "repository_root": "/same"}},
            },
            "actionable": ["A", "B"],
            "component": {"A": {"A", "B"}, "B": {"A", "B"}},
            "repository_key_for": {
                "A": qg._repository_key({"repository_root": "/same"}, boom),
                "B": qg._repository_key({"repository_root": "/same"}, boom),
            },
        }
        result = qg.forked_head_findings(pass_data)
        self.assertEqual(result["retire"], [])
        self.assertEqual(
            [d["reason"] for d in result["defer"]],
            ["repository identity unresolved"] * 2)

    def test_equal_unresolved_keys_still_never_match_automatically(self):
        from agentos import queue_groom as qg

        def boom(_root):
            raise RuntimeError("identity unavailable")

        a = qg._repository_key({"repository_root": "/same"}, boom)
        b = qg._repository_key({"repository_root": "/same"}, boom)
        self.assertEqual(a, b)  # equality holds, but...
        self.assertFalse(qg._key_resolved(a))  # ...automatic paths refuse


class QueueGroomTest(NativeGraphCase):
    def setUp(self):
        # Named, not super(): MissingRootProbeTest borrows this setUp.
        NativeGraphCase.setUp(self)
        self.enterContext(mock.patch.dict(
            os.environ, {"AGENTOS_STATE_ROOT": str(self.root)}))
        policy_mod.reset_store()
        self.addCleanup(policy_mod.reset_store)
        self.service = self.make_service()

    def idea(
        self, text: str, status: str = "queued", *,
        repository_root: object = "/repo",
    ):
        payload = {
            "text": text, "tags": [], "status": status,
        }
        if repository_root is not None:
            payload["repository_root"] = repository_root
        return self.graph.put_node(
            "Idea", payload, {"creator": "test"})

    def add_completed_match(
        self, text: str, *, sha: str | None = "a" * 40,
        extra_sha: str | None = None, repository_root: object = "/repo",
    ):
        queued = self.idea(text, repository_root=repository_root)
        completed = self.idea(
            text, "planning", repository_root=repository_root)
        mission, run, pull_request, receipt = self.add_merge_chain(
            completed, text, sha=sha)
        extra_receipt = None
        if extra_sha is not None:
            extra_receipt = self.graph.put_node(
                "Receipt", {
                    "effect": "merge", "run": run.id, "sha": extra_sha,
                }, {"creator": "test"})
            self.graph.put_edge(
                extra_receipt.id, pull_request.id, "receipt_of")
        return queued, mission, receipt, extra_receipt

    def add_merge_chain(self, idea, text: str, *, sha: str | None = "a" * 40):
        """Planning Conversation -> Mission -> Run -> PullRequest <- merge Receipt."""
        conversation = self.graph.put_node(
            "Conversation", {"turns": []}, {"creator": "test"})
        mission = self.graph.put_node(
            "Mission", {"goal": text}, {"creator": "test"})
        run = self.graph.put_node("Run", {}, {"creator": "test"})
        pull_request = self.graph.put_node(
            "PullRequest", {"number": 7}, {"creator": "test"})
        payload = {"effect": "merge", "run": run.id}
        if sha is not None:
            payload["sha"] = sha
        receipt = self.graph.put_node(
            "Receipt", payload, {"creator": "test"})
        self.graph.put_edge(conversation.id, idea.id, "derived_from")
        self.graph.put_edge(conversation.id, mission.id, "proposes")
        self.graph.put_edge(mission.id, run.id, "executed_as")
        self.graph.put_edge(run.id, pull_request.id, "delivered_as")
        self.graph.put_edge(receipt.id, pull_request.id, "receipt_of")
        return mission, run, pull_request, receipt

    def head(self, idea_id: str):
        return self.service.idea_lifecycle(idea_id)[1]

    def graph_rows(self):
        """Every project node by id, and every asserted edge in id order."""
        nodes = {node.id: (node.type, node.payload)
                 for kind in sorted(NODE_TYPES)
                 for node in self.graph.iter_type(kind, newest_first=False)}
        edges = sorted((edge.id, edge.src, edge.dst, edge.type, edge.kind)
                       for identity in nodes
                       for edge, _ in self.graph.neighbors(identity))
        return nodes, edges

    def groom_report(self, resolver=_raw_root_identity):
        """The shared matcher's report over this project's native graph."""
        nodes = {node.id: {"type": node.type, "payload": node.payload}
                 for kind in MATCHED_NODE_TYPES
                 for node in self.graph.iter_type(kind, newest_first=False)}
        edges = [(src, dst, kind) for _, src, dst, kind, _ in
                 self.graph_rows()[1] if kind in MATCHED_EDGE_TYPES]
        return queue_groom.groom_report_from_records(
            nodes, edges, canonical_repository_identity=resolver)

    def groom_inputs(self, resolver=_raw_root_identity):
        """(completed matches, idea pass) as the native sweep loads them."""
        return groom_reads.load(
            self.graph, canonical_repository_identity=resolver)

    def groom_receipts(self):
        return [
            dict(node.payload) for node in self.graph.iter_type(
                "Receipt", newest_first=False,
                payload={"effect": "queue_groom_sweep"})
        ]

    def groom_state(self):
        latest = groom_bookkeeping.latest(self.graph)
        if latest is None:
            return None
        return {
            "heartbeat_at": latest["observed_at"],
            "observation_json": json.dumps({
                "observed_at": latest["observed_at"],
                "outcome": latest["outcome"]}),
            "accepted_fingerprint": latest["fingerprint"],
        }

    def assert_no_lifecycle_change(self, before):
        """Every enabled pass appends exactly one Receipt and nothing else."""
        nodes, edges = self.graph_rows()
        before_nodes, before_edges = before
        self.assertEqual(edges, before_edges)
        added = [nodes[identity] for identity in nodes
                 if identity not in before_nodes]
        self.assertEqual(
            {identity: nodes[identity] for identity in before_nodes},
            before_nodes)
        self.assertEqual(len(added), 1)
        self.assertEqual(added[0][0], "Receipt")
        self.assertEqual(added[0][1]["effect"], "queue_groom_sweep")

    def test_shared_matcher_preserves_fastlane_report_parity(self):
        self.add_completed_match("already shipped")
        self.idea("duplicate only")
        self.idea("duplicate only")

        shared = self.groom_report()
        fastlane = load_fastlane()._groom_report

        # fastlane's report is the shared matcher itself: its SQLite read
        # hands groom_report_from_records the records read natively here.
        self.assertIs(fastlane, queue_groom.groom_report)
        self.assertEqual(list(shared), ["duplicate_groups", "already_merged"])
        self.assertEqual(len(shared["duplicate_groups"]), 2)
        self.assertEqual(len(shared["already_merged"]), 1)

    def test_housekeeping_retires_once_with_deterministic_full_evidence(self):
        queued, mission, receipt, later_receipt = self.add_completed_match(
            "retire automatically", sha="b" * 40, extra_sha="c" * 40)

        outcomes = self.service.reconcile_supersession_cleanup()

        self.assertEqual(outcomes, [])
        retired = self.head(queued.id)
        self.assertEqual(retired.payload["status"], "retired")
        reason = retired.payload["retirement_reason"]
        self.assertIn(mission.id, reason)
        self.assertIn("b" * 40, reason)
        self.assertIn(receipt.id, reason)
        self.assertNotIn(later_receipt.id, reason)
        lifecycle_count = len(self.service.idea_lifecycle(queued.id)[2])

        self.service.reconcile_supersession_cleanup()

        self.assertEqual(len(self.service.idea_lifecycle(queued.id)[2]),
                         lifecycle_count)

    def test_dependency_retired_without_landing_retires_the_dependent(self):
        from agentos import brain_delegation
        dead = self.idea("Base work")
        retired = self.graph.put_node("Idea", {**dead.payload, "status": "retired",
                                               "retirement_reason": "owner dropped it"}, {"creator": "test"})
        self.graph.put_edge(retired.id, dead.id, "supersedes")
        live = self.idea("Live base")
        blocked = self.idea(f"Follow-up\n\n## Dependencies\n{dead.id}")
        waiting = self.idea(f"Follow-up two\n\n## Dependencies\n{live.id}")
        self.assertTrue(brain_delegation.dead_dependencies(self.graph, blocked))
        self.assertEqual(brain_delegation.dead_dependencies(self.graph, waiting), [])

        self.service._run_queue_auto_groom()

        head = self.head(blocked.id)
        self.assertEqual(head.payload["status"], "retired")
        self.assertIn(dead.id, head.payload["retirement_reason"])
        self.assertTrue(head.payload["retirement_reason"].startswith("queue grooming: dependency"))
        self.assertIn('retired with reason "owner dropped it"', head.payload["retirement_reason"])
        chained = self.idea(f"Follow-up three\n\n## Dependencies\n{blocked.id}")
        self.assertTrue(brain_delegation.dead_dependencies(self.graph, chained),
                        "a dead-dependency retirement is not landed evidence")
        self.assertEqual(self.head(waiting.id).payload["status"], "queued",
                         "a dependency that is merely unmerged keeps the Idea queued")

    def retired_dependency(self, text, reason):
        dependency = self.idea(text)
        retired = self.graph.put_node("Idea", {
            **dependency.payload, "status": "retired", "retirement_reason": reason},
            {"creator": "test"})
        self.graph.put_edge(retired.id, dependency.id, "supersedes")
        return dependency

    def test_groom_keeps_dependents_of_delivered_or_requeued_work(self):
        """2026-11-02: E19, E26, E27 and E23 were dropped although their
        dependencies had landed or had been re-queued as a fresh Idea."""
        from agentos import brain_delegation
        e20 = self.retired_dependency("E20 proof of customer value", (
            "Delivered by mission 01M5ZNGN7VMTFGATAAWBW16RTK (PR 1300, merged "
            "2026-10-27T22:25Z): the proof-of-value path is live."))
        e15 = self.retired_dependency("E15 core on Fly", (
            "Shipped: containers/core and agentos/core_supervisor.py run the "
            "core on Fly since 2026-10-10."))
        fresh = self.idea("E22 fresh install and readiness")
        e22 = self.retired_dependency("E22 install and readiness", (
            f"Re-queued as a fresh idea {fresh.id} after its planning attempts "
            "ran out on correction loops fixed in 3f1eaa1f."))
        dependents = {
            "E19": self.idea(f"E19 follow-up\n\n## Dependencies\n{e20.id}"),
            "E26": self.idea(f"E26 follow-up\n\n## Dependencies\n{e20.id}"),
            "E27": self.idea(f"E27 follow-up\n\n## Dependencies\n{e15.id}"),
            "E23": self.idea(f"E23 follow-up\n\n## Dependencies\n{e22.id}"),
        }

        self.service._run_queue_auto_groom()

        for label, dependent in dependents.items():
            with self.subTest(label):
                self.assertEqual(self.head(dependent.id).payload["status"], "queued")
        self.assertEqual(brain_delegation.unmet_dependencies(self.graph, dependents["E19"]), [])
        self.assertEqual(brain_delegation.unmet_dependencies(self.graph, dependents["E27"]), [])
        waiting = brain_delegation.unmet_dependencies(self.graph, dependents["E23"])
        self.assertEqual([item["node_id"] for item in waiting], [e22.id],
                         "E23 waits for the fresh E22 to land")

    def test_groom_retirement_names_the_dead_dependency_reason(self):
        reason = "Parked by owner: " + "the plan moved elsewhere. " * 12
        parked = self.retired_dependency("Parked base", reason)
        dependent = self.idea(f"Parked follow-up\n\n## Dependencies\n{parked.id}")

        self.service._run_queue_auto_groom()

        written = self.head(dependent.id).payload["retirement_reason"]
        self.assertTrue(written.startswith(
            f"queue grooming: dependency retired without landing: {parked.id}; "))
        self.assertIn(f'{parked.id} was retired with reason "{reason.strip()[:200]}"', written)
        self.assertNotIn(reason.strip()[:201], written)
        self.assertTrue(written.endswith("re-queue the dependency or drop the Dependencies entry"))

    def test_groom_retires_own_merged_family_once_with_mission_evidence(self):
        queued, mission, receipt, _ = self.add_completed_match(
            "own merged family", sha="b" * 40)
        completed = next(
            node for node in self.graph.nodes_of_type("Idea")
            if node.payload.get("status") == "planning")
        # The queued revision and delivered revision share one Idea family.
        self.graph.put_edge(queued.id, completed.id, "supersedes")

        self.service._run_queue_auto_groom()

        retired = self.head(queued.id)
        self.assertEqual(retired.payload["status"], "retired")
        self.assertIn(mission.id, retired.payload["retirement_reason"])
        evidence = self.groom_receipts()[0]["retired"][0]["evidence"]
        self.assertEqual(evidence["mission_id"], mission.id)
        self.assertEqual(evidence["merge_receipt_id"], receipt.id)
        self.assertEqual(evidence["merge_sha"], "b" * 40)
        lifecycle_size = len(self.service.idea_lifecycle(queued.id)[2])

        self.service._run_queue_auto_groom()

        self.assertEqual(len(self.service.idea_lifecycle(queued.id)[2]),
                         lifecycle_size)
        self.assertEqual(self.groom_receipts()[-1]["retired"], [])
        self.assertEqual(self.graph.nodes_of_type("Decision", limit=1000), [])

    def test_native_guard_ignores_only_planning_that_ended_merged(self):
        """A delivered revision's planning Conversation is history, not a
        claim; a family whose planning is still live is never retired."""
        merged = self.idea("guard merged family")
        delivered = self.idea("guard merged family", "planning")
        self.add_merge_chain(delivered, "guard merged family")
        self.graph.put_edge(merged.id, delivered.id, "supersedes")
        live = self.idea("guard live family")
        planning = self.idea("guard live family", "planning")
        conversation = self.graph.put_node(
            "Conversation", {"turns": []}, {"creator": "test"})
        self.graph.put_edge(conversation.id, planning.id, "derived_from")
        self.graph.put_edge(live.id, planning.id, "supersedes")

        self.assertTrue(groom_auto_retire.retire_if_actionable(
            self.graph, merged.id, "merged family"))
        self.assertEqual(self.head(merged.id).payload["retirement_reason"],
                         "merged family")
        before = self.graph_rows()
        self.assertFalse(groom_auto_retire.retire_if_actionable(
            self.graph, live.id, "live family"))
        self.assertEqual(self.graph_rows(), before)
        self.assertEqual(self.head(live.id).id, live.id)

    def test_a_family_with_nothing_to_retire_never_takes_the_write_lock(self):
        """2026-11-14: retire_if_actionable held the workspace journal lock
        722 s in 80 minutes, mostly to answer no."""
        live = self.idea("lock live family")
        planning = self.idea("lock live family", "planning")
        conversation = self.graph.put_node(
            "Conversation", {"turns": []}, {"creator": "test"})
        self.graph.put_edge(conversation.id, planning.id, "derived_from")
        self.graph.put_edge(live.id, planning.id, "supersedes")
        merged = self.idea("lock merged family")
        delivered = self.idea("lock merged family", "planning")
        self.add_merge_chain(delivered, "lock merged family")
        self.graph.put_edge(merged.id, delivered.id, "supersedes")
        with mock.patch.object(self.graph, "transaction",
                               side_effect=AssertionError("write lock taken")):
            self.assertFalse(groom_auto_retire.retire_if_actionable(
                self.graph, live.id, "live family"))
        opened = []
        real = type(self.graph).transaction
        def counted(graph):
            opened.append(1)
            return real(graph)
        with mock.patch.object(type(self.graph), "transaction", counted):
            self.assertTrue(groom_auto_retire.retire_if_actionable(
                self.graph, merged.id, "merged family"))
        self.assertEqual(len(opened), 1)

    def test_a_merged_piece_of_an_idea_with_open_requirements_never_takes_the_write_lock(self):
        """2026-11-14: retire_current refused open requirements inside the
        write lock, rolled back, and the sweep retried it 106 times."""
        open_head = self.graph.put_node("Idea", {
            "text": "lock partly delivered", "tags": [], "status": "queued", "repository_root": "/repo",
            "requirements": [{"id": "R1", "text": "first"}, {"id": "R2", "text": "second"}],
            "delivered_requirements": ["R1"]}, {"creator": "test"})
        delivered = self.idea("lock partly delivered", "planning")
        self.add_merge_chain(delivered, "lock partly delivered")
        self.graph.put_edge(open_head.id, delivered.id, "supersedes")
        with mock.patch.object(self.graph, "transaction",
                               side_effect=AssertionError("write lock taken")):
            self.assertFalse(groom_auto_retire.retire_if_actionable(
                self.graph, open_head.id, "partly delivered"))
        self.assertEqual(self.head(open_head.id).id, open_head.id)

    def test_hot_reloaded_policy_false_prevents_all_groom_mutation(self):
        queued, _, _, _ = self.add_completed_match("disabled")
        self.assertIs(policy_mod.get_bool("queue.auto_groom"), True)
        policy_path = self.root / "policy.json"
        policy_path.write_text(json.dumps({
            "version": 1, "values": {"queue.auto_groom": False},
        }), encoding="utf-8")
        future = time.time() + 1.0
        os.utime(policy_path, (future, future))
        before = self.graph_rows()

        self.service._run_queue_auto_groom()

        self.assertEqual(self.graph_rows(), before)
        self.assertEqual(self.head(queued.id).id, queued.id)
        self.assertIs(policy_mod.get_bool("queue.auto_groom"), False)

    def test_repeated_action_free_sweeps_only_advance_operational_state(self):
        observed = ["2026-08-27T01:00:00.000Z", "2026-08-27T01:03:00.000Z"]

        with mock.patch("agentos.service.utc_now", side_effect=observed):
            self.service._run_queue_auto_groom()
            first = self.groom_state()
            self.service._run_queue_auto_groom()

        self.assertEqual(len(self.groom_receipts()), 1)
        latest = self.groom_state()
        self.assertEqual(first["heartbeat_at"], observed[0])
        self.assertEqual(latest["heartbeat_at"], observed[1])
        observation = json.loads(latest["observation_json"])
        self.assertEqual(observation["observed_at"], observed[1])
        self.assertTrue(all(not values for values in
                            observation["outcome"].values()))
        self.assertEqual(
            latest["accepted_fingerprint"],
            self.groom_receipts()[0]["fingerprint"],
        )

    def test_restart_reuses_fingerprint_then_changed_outcome_appends(self):
        self.service._run_queue_auto_groom()
        accepted = self.groom_state()["accepted_fingerprint"]
        restarted = self.make_service()

        restarted._run_queue_auto_groom()

        self.assertEqual(len(self.groom_receipts()), 1)
        self.assertEqual(
            self.groom_state()["accepted_fingerprint"], accepted)
        idea = self.idea("Repair exact-main gate failure at " + "a" * 40)
        restarted._run_queue_auto_groom()
        self.assertEqual(len(self.groom_receipts()), 2)
        self.assertEqual(
            [item["idea_id"] for item in
             self.groom_receipts()[-1]["deferred"]],
            [idea.id],
        )

    def test_deterministic_weekly_trace_collapses_action_free_runs(self):
        """1,250 poll outcomes: 313 empty, 58 groups, max run 163."""
        def outcome(**changed):
            value = {
                "retired": [], "suggested": [], "deferred": [], "kept": [],
                "withdrawn": [], "degraded": [],
            }
            value.update(changed)
            return value

        empty_lengths = [163, 15] + [5] * 27
        ordinary_groups = [
            (outcome(deferred=[{
                "idea_id": f"deferred-{index}",
                "reason": f"observation-{index}", "evidence": {},
            }]), length)
            for index, length in enumerate([53] + [38] * 23)
        ]
        consequential_groups = [
            (outcome(retired=[{"idea_id": "retired", "reason": "merged",
                               "evidence": {"sha": "a" * 40}}]), 2),
            (outcome(kept=[{"idea_id": "kept", "reason": "red tip",
                            "evidence": {"sha": "b" * 40}}]), 2),
            (outcome(suggested=[{"idea_id": "suggested",
                                 "decision_id": "decision", "evidence": []}]), 2),
            (outcome(withdrawn=[{"idea_id": "withdrawn",
                                 "decision_id": "stale", "reason": "newer"}]), 2),
            (outcome(degraded=[{"stage": "load", "reason": "RuntimeError"}]), 2),
        ]
        nonempty_groups = ordinary_groups + consequential_groups
        trace = []
        for index, empty_length in enumerate(empty_lengths):
            trace.append((outcome(), empty_length, False))
            group, length = nonempty_groups[index]
            trace.append((group, length, index >= len(ordinary_groups)))

        poll_count = 0
        empty_count = 0
        for group, length, _consequential in trace:
            for _ in range(length):
                self.service._record_queue_groom_receipt(group)
            poll_count += length
            empty_count += length if not any(group.values()) else 0

        self.assertEqual(poll_count, 1_250)
        self.assertEqual(empty_count, 313)
        self.assertEqual(len(trace), 58)
        self.assertEqual(max(length for _, length, _ in trace), 163)
        self.assertEqual(len(self.groom_receipts()), len(trace))
        # Since schema version 39 only the 58 changes are journal rows, not all 1,250 polls.
        self.assertEqual(self.admin.execute(
            "SELECT count(*) FROM agentos.journal WHERE workspace_id=%s AND kind=%s",
            (self.scope.workspace, groom_bookkeeping.KIND)).fetchone()[0], len(trace))
        self.assertEqual(groom_bookkeeping.latest(self.graph)["version"], poll_count - 1)

    def test_identical_shared_loading_errors_append_one_changed_receipt(self):
        before = self.graph_rows()
        original = groom_reads.load

        def broken(*args, **kwargs):
            raise RuntimeError("shared projection unavailable")

        groom_reads.load = broken
        try:
            self.service._run_queue_auto_groom()
            self.service._run_queue_auto_groom()
        finally:
            groom_reads.load = original

        nodes, edges = self.graph_rows()
        self.assertEqual(edges, before[1])
        self.assertEqual(len(nodes) - len(before[0]), 1)
        self.assertEqual(len(self.groom_receipts()), 1)
        receipt = self.groom_receipts()[-1]
        self.assertEqual(receipt["degraded"],
                         [{"stage": "load", "reason": "RuntimeError"}])
        for bucket in ("retired", "suggested", "deferred", "kept"):
            self.assertEqual(receipt[bucket], [])

    def test_incomplete_merge_receipt_stays_manually_reportable(self):
        queued, _, _, _ = self.add_completed_match("missing sha", sha=None)

        report = self.groom_report()

        self.assertEqual(len(report["already_merged"]), 1)
        self.assertNotIn("merge_sha", report["already_merged"][0]["evidence"][0])
        self.assertEqual(self.groom_inputs()[0], [])
        before = self.graph_rows()
        self.service._run_queue_auto_groom()
        self.assert_no_lifecycle_change(before)
        self.assertEqual(self.head(queued.id).id, queued.id)

    def test_duplicate_group_without_merge_proof_is_read_only(self):
        first = self.idea("same queued text")
        second = self.idea("same queued text")

        report = self.groom_report()

        self.assertEqual(len(report["duplicate_groups"]), 1)
        self.assertEqual(report["already_merged"], [])
        before = self.graph_rows()
        self.service._run_queue_auto_groom()
        self.assert_no_lifecycle_change(before)
        self.assertEqual(self.head(first.id).id, first.id)
        self.assertEqual(self.head(second.id).id, second.id)

    def test_same_text_in_different_repositories_is_not_a_duplicate(self):
        self.idea("repository scoped", repository_root="/repo-a")
        self.idea("repository scoped", repository_root="/repo-b")

        report = self.groom_report()

        self.assertEqual(report["duplicate_groups"], [])

    def test_merge_evidence_cannot_cross_repository_roots(self):
        self.idea("repository scoped merge")
        completed = self.idea("repository scoped merge", "planning")
        replacement = self.graph.put_node(
            "Idea", {**dict(completed.payload), "repository_root": "/repo-b"},
            {"creator": "test"})
        # The delivered planning derives from the /repo-b revision only.
        self.add_merge_chain(replacement, "repository scoped merge")

        self.assertEqual(self.groom_report()["already_merged"], [])
        self.assertEqual(self.groom_inputs()[0], [])

    def test_rootless_merge_evidence_is_manual_only(self):
        # Both revisions were recorded before Ideas carried a repository root.
        queued, _, _, _ = self.add_completed_match(
            "historical rootless", repository_root=None)

        self.assertEqual(len(self.groom_report()["already_merged"]), 1)
        self.assertEqual(self.groom_inputs()[0], [])
        before = self.graph_rows()
        self.service._run_queue_auto_groom()
        self.assert_no_lifecycle_change(before)
        self.assertEqual(self.head(queued.id).id, queued.id)

    def test_supersedes_revision_chains_are_repository_bounded(self):
        old = self.idea("bounded chain", repository_root="/repo-a")
        same_repo = self.idea("bounded chain", repository_root="/repo-a")
        independent = self.idea("bounded chain", repository_root="/repo-a")
        other_repo = self.idea("bounded chain", repository_root="/repo-b")
        self.graph.put_edge(same_repo.id, old.id, "supersedes")
        self.graph.put_edge(other_repo.id, same_repo.id, "supersedes")

        report = self.groom_report()

        self.assertEqual(len(report["duplicate_groups"]), 1)
        group = report["duplicate_groups"][0]
        self.assertEqual(group["queued_idea_ids"],
                         sorted([same_repo.id, independent.id]))
        lifecycle_ids = [item["idea_ids"]
                         for item in group["matched_lifecycles"]]
        self.assertIn(sorted([old.id, same_repo.id]), lifecycle_ids)
        self.assertIn([independent.id], lifecycle_ids)
        self.assertNotIn(other_repo.id, {
            idea_id for ids in lifecycle_ids for idea_id in ids
        })

    def test_canonical_identity_unifies_duplicate_detection_across_differing_raw_roots(self):
        def resolver(root):
            return {"/checkout-a": "repo-x", "/checkout-b": "repo-x"}[root]

        first = self.idea("canonical duplicate", repository_root="/checkout-a")
        second = self.idea("canonical duplicate", repository_root="/checkout-b")

        report = self.groom_report(resolver)

        self.assertEqual(len(report["duplicate_groups"]), 1)
        self.assertEqual(report["duplicate_groups"][0]["queued_idea_ids"],
                          sorted([first.id, second.id]))

    def test_canonical_identity_unifies_revision_chains_across_differing_raw_roots(self):
        def resolver(root):
            return {"/checkout-a": "repo-x", "/checkout-b": "repo-x",
                     "/checkout-c": "repo-y"}[root]

        old = self.idea("canonical chain", repository_root="/checkout-a")
        head = self.idea("canonical chain", repository_root="/checkout-b")
        independent = self.idea("canonical chain", repository_root="/checkout-a")
        other_repo = self.idea("canonical chain", repository_root="/checkout-c")
        self.graph.put_edge(head.id, old.id, "supersedes")

        report = self.groom_report(resolver)

        self.assertEqual(len(report["duplicate_groups"]), 1)
        group = report["duplicate_groups"][0]
        self.assertEqual(group["queued_idea_ids"],
                          sorted([head.id, independent.id]))
        lifecycle_ids = [item["idea_ids"]
                         for item in group["matched_lifecycles"]]
        self.assertIn(sorted([old.id, head.id]), lifecycle_ids)
        self.assertIn([independent.id], lifecycle_ids)
        self.assertNotIn(other_repo.id, {
            idea_id for ids in lifecycle_ids for idea_id in ids
        })

    def test_canonical_identity_unifies_merge_evidence_across_differing_raw_roots(self):
        def resolver(root):
            return {"/checkout-a": "repo-x", "/checkout-b": "repo-x"}[root]

        queued = self.idea("cross-root merge", repository_root="/checkout-a")
        completed = self.idea(
            "cross-root merge", "planning", repository_root="/checkout-b")
        self.add_merge_chain(completed, "cross-root merge", sha="d" * 40)

        report = self.groom_report(resolver)
        matches = self.groom_inputs(resolver)[0]

        self.assertEqual(len(report["already_merged"]), 1)
        self.assertEqual(report["already_merged"][0]["queued_idea_id"], queued.id)
        self.assertEqual(len(matches), 1)
        self.assertEqual(matches[0]["queued_idea_id"], queued.id)

    def test_differing_canonical_identities_remain_scoped_apart(self):
        def resolver(root):
            return {"/checkout-a": "repo-x", "/checkout-b": "repo-y"}[root]

        self.idea("scoped apart", repository_root="/checkout-a")
        self.idea("scoped apart", repository_root="/checkout-b")

        report = self.groom_report(resolver)

        self.assertEqual(report["duplicate_groups"], [])

    def test_resolver_failure_on_one_root_fails_open_without_aborting_the_pass(self):
        def resolver(root):
            if root == "/checkout-bad":
                raise ValueError("cannot resolve this historical root")
            return root

        first_bad = self.idea("fails open", repository_root="/checkout-bad")
        second_bad = self.idea("fails open", repository_root="/checkout-bad")
        first_good = self.idea("resolves fine", repository_root="/checkout-good")
        second_good = self.idea("resolves fine", repository_root="/checkout-good")

        report = self.groom_report(resolver)

        groups = {group["text"]: group["queued_idea_ids"]
                  for group in report["duplicate_groups"]}
        self.assertEqual(groups["fails open"],
                          sorted([first_bad.id, second_bad.id]))
        self.assertEqual(groups["resolves fine"],
                          sorted([first_good.id, second_good.id]))

        matches = self.groom_inputs(resolver)[0]
        self.assertEqual(matches, [])

    def test_lifecycle_races_skip_ineligible_ideas_and_continue(self):
        retired, _, _, _ = self.add_completed_match("race retired")
        planned, _, _, _ = self.add_completed_match("race planned")
        claimed, _, _, _ = self.add_completed_match("race claimed")
        eligible, _, _, _ = self.add_completed_match("race eligible")
        real_load = groom_reads.load

        def match_then_race(graph, *, canonical_repository_identity):
            loaded = real_load(
                graph, canonical_repository_identity=canonical_repository_identity)
            self.service.retire_idea(retired.id, "concurrent retirement")
            planning = self.graph.put_node(
                "Idea", {**dict(planned.payload), "status": "planning"},
                {"creator": "concurrent planner"})
            self.graph.put_edge(planning.id, planned.id, "supersedes")
            jobs = JobStore(self.database, BlobStore(self.root / "blobs"))
            jobs.accept(self.scope, self.project, job_id="active-job",
                        kind="plan", request={"idea_id": claimed.id})
            jobs.claim(self.scope, self.project, "active-job",
                       expected_version=0)  # running
            return loaded

        with mock.patch(
            "agentos.storage.groom_reads.load",
            side_effect=match_then_race,
        ):
            self.service._run_queue_auto_groom()

        self.assertEqual(self.head(retired.id).payload["retirement_reason"],
                         "concurrent retirement")
        self.assertEqual(self.head(planned.id).payload["status"], "planning")
        self.assertEqual(self.head(claimed.id).id, claimed.id)
        self.assertEqual(self.head(eligible.id).payload["status"], "retired")


class FakeProbe:
    """Hermetic OriginMainProbe double recording every probe call.

    ``paths``/``symbols`` are DELIVERED artifacts (present at the authority
    AND touched after the idea was queued).  ``stale_paths``/``stale_symbols``
    exist at the authority but predate the idea — never delivery evidence.
    """

    def __init__(self, authority: str = "e" * 40, *, paths=(), symbols=(),
                 stale_paths=(), stale_symbols=(),
                 pr_commits: dict | None = None,
                 idea_commits: dict | None = None, fail: bool = False):
        self._authority = authority
        self._paths = set(paths)
        self._symbols = set(symbols)
        self._stale_paths = set(stale_paths)
        self._stale_symbols = set(stale_symbols)
        self._pr_commits = dict(pr_commits or {})
        self._idea_commits = dict(idea_commits or {})
        self._fail = fail
        self.calls: list[tuple] = []

    def authority(self, root: str) -> str:
        self.calls.append(("authority", root))
        if self._fail:
            raise queue_groom.ProbeUnavailable("fetch failed")
        return self._authority

    def path_delivered(self, root: str, authority: str, path: str,
                       queued_at: str) -> bool:
        self.calls.append(("path", authority, path, queued_at))
        return path in self._paths and path not in self._stale_paths

    def symbol_delivered(self, root: str, authority: str, symbol: str,
                         queued_at: str) -> bool:
        self.calls.append(("symbol", authority, symbol, queued_at))
        return symbol in self._symbols and symbol not in self._stale_symbols

    def merged_pr_commit(self, root: str, authority: str, pr_number: int,
                         idea_id: str) -> str | None:
        self.calls.append(("pr", authority, pr_number, idea_id))
        return self._pr_commits.get((pr_number, idea_id))

    def idea_commit(self, root: str, authority: str,
                    idea_id: str) -> str | None:
        self.calls.append(("commit", authority, idea_id))
        return self._idea_commits.get(idea_id)


class GateRepairGroomTest(QueueGroomTest):
    def gate_repair_idea(self, sha: str, *, tag: bool = True,
                         shaped_text: bool = True):
        text = (f"Repair exact-main gate failure at {sha}\n\nOutcome: fix."
                if shaped_text else f"Gate repair work for {sha}")
        return self.graph.put_node("Idea", {
            "text": text,
            "tags": ["brain-gate-repair"] if tag else [],
            "status": "queued", "repository_root": "/repo",
        }, {"creator": "brain"})

    def write_attestation(self, *, failed: str | None = None,
                          deployed: str | None = "d" * 40,
                          checkout: str = "/repo"):
        data = {"schema": 1, "checkout": checkout}
        if deployed is not None:
            data["deployed_commit"] = deployed
        if failed is not None:
            data["failed_candidate"] = {"commit": failed}
        self.service.state_root.mkdir(parents=True, exist_ok=True)
        (self.service.state_root / "continuous-deploy.json").write_text(
            json.dumps(data), encoding="utf-8")

    def test_recognition_by_tag_or_exact_text_shape(self):
        sha = "a" * 40
        shaped = {
            "text": f"Repair exact-main gate failure at {sha}\n\nmore",
            "tags": [],
        }
        tagged = {"text": "anything", "tags": ["brain-gate-repair"]}
        plain = {"text": "repair the gate sometime", "tags": []}
        self.assertTrue(queue_groom.is_gate_repair_idea(shaped))
        self.assertTrue(queue_groom.is_gate_repair_idea(tagged))
        self.assertFalse(queue_groom.is_gate_repair_idea(plain))
        self.assertEqual(queue_groom.gate_repair_target(shaped), sha)
        self.assertIsNone(queue_groom.gate_repair_target(tagged))
        self.assertIsNone(queue_groom.gate_repair_target(plain))

    def test_retires_once_parked_red_tip_has_moved(self):
        sha, other = "a" * 40, "b" * 40
        idea = self.gate_repair_idea(sha)
        self.write_attestation(failed=other)

        self.service._run_queue_auto_groom()

        retired = self.head(idea.id)
        self.assertEqual(retired.payload["status"], "retired")
        reason = retired.payload["retirement_reason"]
        self.assertIn(sha, reason)
        self.assertIn(other, reason)
        receipts = self.groom_receipts()
        self.assertEqual(len(receipts), 1)
        self.assertEqual([item["idea_id"] for item in receipts[0]["retired"]],
                         [idea.id])

        lifecycle_count = len(self.service.idea_lifecycle(idea.id)[2])
        self.service._run_queue_auto_groom()

        self.assertEqual(len(self.service.idea_lifecycle(idea.id)[2]),
                         lifecycle_count)
        self.assertEqual(len(self.groom_receipts()), 2)
        self.assertEqual(self.groom_receipts()[1]["retired"], [])

    def test_kept_while_sha_is_still_the_parked_red_tip(self):
        sha = "a" * 40
        idea = self.gate_repair_idea(sha)
        self.write_attestation(failed=sha)

        self.service._run_queue_auto_groom()

        self.assertEqual(self.head(idea.id).id, idea.id)
        self.assertEqual(self.head(idea.id).payload["status"], "queued")
        receipt = self.groom_receipts()[0]
        self.assertEqual(receipt["retired"], [])
        self.assertEqual([item["idea_id"] for item in receipt["kept"]],
                         [idea.id])

        self.service._run_queue_auto_groom()

        self.assertEqual(len(self.groom_receipts()), 1)
        self.assertEqual(
            [item["idea_id"] for item in self.groom_receipts()[0]["kept"]],
            [idea.id],
        )

    def test_deferred_when_deploy_evidence_is_unavailable(self):
        idea = self.gate_repair_idea("a" * 40)

        self.service._run_queue_auto_groom()

        self.assertEqual(self.head(idea.id).id, idea.id)
        receipt = self.groom_receipts()[0]
        self.assertEqual(receipt["retired"], [])
        self.assertEqual([item["idea_id"] for item in receipt["deferred"]],
                         [idea.id])
        self.assertIn("unavailable", receipt["deferred"][0]["reason"])

    def test_trailing_text_after_the_sha_is_not_recognized(self):
        """The exact title shape ends at the SHA (reviewer blocker,
        round 7): same-line trailing text must never auto-retire."""
        sha = "b" * 40
        good = f"Repair exact-main gate failure at {sha}"
        self.assertIsNotNone(
            queue_groom.GATE_REPAIR_TITLE_RE.match(good))
        self.assertIsNotNone(
            queue_groom.GATE_REPAIR_TITLE_RE.match(good + "\nbody"))
        self.assertIsNone(queue_groom.GATE_REPAIR_TITLE_RE.match(
            good + " and other work"))

    def test_malformed_attestation_commit_defers_the_pass(self):
        """A present-but-invalid commit is unverifiable evidence: the
        projection defers (None) instead of deciding (reviewer blocker,
        round 7)."""
        base = {"checkout": "/repo",
                "failed_candidate": {"commit": "unknown"}}
        self.assertIsNone(queue_groom.deploy_evidence_from_attestation(
            base, _raw_root_identity))
        self.assertIsNone(queue_groom.deploy_evidence_from_attestation(
            {"checkout": "/repo", "deployed_commit": "not-a-sha"},
            _raw_root_identity))
        cleared = queue_groom.deploy_evidence_from_attestation(
            {"checkout": "/repo", "deployed_commit": "c" * 40},
            _raw_root_identity)
        self.assertIsNotNone(cleared)
        self.assertIsNone(cleared["failed_candidate"])

    def test_text_shape_without_tag_is_recognized(self):
        idea = self.gate_repair_idea("a" * 40, tag=False)
        self.write_attestation(failed="b" * 40)

        self.service._run_queue_auto_groom()

        self.assertEqual(self.head(idea.id).payload["status"], "retired")

    def test_attestation_for_another_repository_defers(self):
        idea = self.gate_repair_idea("a" * 40)
        self.write_attestation(failed="b" * 40, checkout="/other-repo")

        self.service._run_queue_auto_groom()

        self.assertEqual(self.head(idea.id).id, idea.id)
        deferred = self.groom_receipts()[0]["deferred"]
        self.assertIn("different repository", deferred[0]["reason"])


class ForkedHeadGroomTest(QueueGroomTest):
    def retired_successors(self, idea_id: str):
        return [node for _, node in self.graph.neighbors(
            idea_id, edge_type="supersedes", direction="in")
            if node.payload.get("status") == "retired"]

    def test_newest_forked_head_is_kept_older_retired(self):
        root = self.idea("Fix the thing")
        older = self.idea("Fix the thing\n\nfirst fork detail")
        newer = self.idea("  fix   the thing\n\nsecond fork detail")
        self.graph.put_edge(older.id, root.id, "supersedes")
        self.graph.put_edge(newer.id, root.id, "supersedes")

        self.service._run_queue_auto_groom()

        successors = self.retired_successors(older.id)
        self.assertEqual(len(successors), 1)
        self.assertIn(newer.id, successors[0].payload["retirement_reason"])
        self.assertEqual(self.retired_successors(newer.id), [])
        self.assertEqual(
            self.graph.require(newer.id).payload["status"], "queued")
        receipt = self.groom_receipts()[0]
        self.assertEqual([item["idea_id"] for item in receipt["retired"]],
                         [older.id])

        self.service._run_queue_auto_groom()

        self.assertEqual(len(self.retired_successors(older.id)), 1)
        self.assertEqual(self.retired_successors(newer.id), [])
        self.assertEqual(self.groom_receipts()[1]["retired"], [])

    def test_independent_lifecycles_are_never_collapsed(self):
        first = self.idea("same first line")
        second = self.idea("same first line")

        self.service._run_queue_auto_groom()

        self.assertEqual(self.retired_successors(first.id), [])
        self.assertEqual(self.retired_successors(second.id), [])
        self.assertEqual(self.groom_receipts()[0]["retired"], [])

    def test_differing_first_lines_in_one_component_are_kept(self):
        root = self.idea("Fix the thing")
        older = self.idea("Fix the thing")
        newer = self.idea("Fix the other thing")
        self.graph.put_edge(older.id, root.id, "supersedes")
        self.graph.put_edge(newer.id, root.id, "supersedes")

        self.service._run_queue_auto_groom()

        self.assertEqual(self.retired_successors(older.id), [])
        self.assertEqual(self.retired_successors(newer.id), [])
        self.assertEqual(self.groom_receipts()[0]["retired"], [])

    def test_cross_repository_fork_is_not_a_component(self):
        older = self.idea("Fix the thing", repository_root="/repo-a")
        newer = self.idea("Fix the thing", repository_root="/repo-b")
        self.graph.put_edge(newer.id, older.id, "supersedes")

        self.service._run_queue_auto_groom()

        self.assertEqual(self.retired_successors(older.id), [])
        self.assertEqual(self.retired_successors(newer.id), [])
        self.assertEqual(self.groom_receipts()[0]["retired"], [])


class DeliverySuggestionTest(QueueGroomTest):
    def install_probe(self, probe: FakeProbe):
        self.service._queue_groom_probe = lambda: probe

    def open_suggestions(self):
        return [node for node in self.graph.nodes_of_type(
            "Decision", limit=1000)
            if node.payload.get("kind") == "queue_groom_retirement"
            and not self.graph.neighbors(
                node.id, edge_type="answers", direction="in")]

    def test_pr_number_match_is_digit_bounded(self):
        """"#42" never matches "#420"/"#142" (reviewer blocker, round 4)."""
        from agentos import queue_groom as qg

        class _Probe(qg.OriginMainProbe):
            def __init__(self, bodies):
                self._bodies = bodies
                self._log_scan_limit = 100

            def _git(self, root, *args):
                class R:
                    returncode = 0
                    stdout = "".join(
                        f"{'a'*40}\x00{body}\x1e" for body in self._bodies)
                return R()

        probe = _Probe(["merges #420 for idea IDEA1"])
        self.assertIsNone(probe.merged_pr_commit("/r", "main", 42, "IDEA1"))
        probe = _Probe(["merges #42 for idea IDEA1"])
        self.assertIsNotNone(probe.merged_pr_commit("/r", "main", 42, "IDEA1"))
        probe = _Probe(["PR #142: unrelated, mentions IDEA1"])
        self.assertIsNone(probe.merged_pr_commit("/r", "main", 42, "IDEA1"))

    def test_retire_answer_refuses_a_newer_live_head(self):
        """TOCTOU guard: a suggestion raised for one head never retires a
        newer queued revision its evidence did not cover (reviewer blocker,
        round 3)."""
        idea = self.idea("Primary deliverable: agentos/queue_groom.py")
        probe = FakeProbe(
            idea_commits={idea.id: "a" * 40},
            paths={"agentos/queue_groom.py"})
        self.install_probe(probe)
        self.service._run_queue_auto_groom()
        suggestion = self.open_suggestions()[0]

        newer = self.idea("Add the helper in agentos/queue_groom.py, plus docs")
        self.graph.put_edge(newer.id, idea.id, "supersedes")

        from agentos.service import ServiceError
        with self.assertRaises(ServiceError) as caught:
            self.service._answer_queue_groom_retirement(
                decision=suggestion, choice="retire", approver="test")
        self.assertEqual(
            caught.exception.code, "queue_groom_retirement.idea_changed")
        # the newer head is untouched and still queued
        head, _ = self.service.idea_queue.resolve_lifecycle(idea.id)
        self.assertEqual(head.id, newer.id)
        self.assertEqual(head.payload.get("status"), "queued")

    def test_generic_answer_never_treats_idea_target_as_mission(self):
        idea = self.idea("Primary deliverable: agentos/queue_groom.py")
        self.install_probe(FakeProbe(
            idea_commits={idea.id: "a" * 40},
            paths={"agentos/queue_groom.py"}))
        self.service._run_queue_auto_groom()
        suggestion = self.open_suggestions()[0]

        result = self.service.answer_decision(
            decision_id=suggestion.id, choice="keep", approver="test")

        self.assertEqual(result["idea_id"], idea.id)
        self.assertEqual(result["choice"], "keep")
        self.assertEqual(self.head(idea.id).payload["status"], "queued")

    def test_idea_commit_precedes_supporting_post_queue_path_evidence(self):
        idea = self.idea("Primary deliverable: agentos/queue_groom.py")
        probe = FakeProbe(paths={"agentos/queue_groom.py"},
                          idea_commits={idea.id: "a" * 40})
        self.install_probe(probe)

        self.service._run_queue_auto_groom()

        suggestions = self.open_suggestions()
        self.assertEqual(len(suggestions), 1)
        payload = suggestions[0].payload
        self.assertEqual(payload["idea_id"], idea.id)
        self.assertEqual(payload["repo_root"], "/repo")
        self.assertEqual(payload["target"], {"idea_id": idea.id})
        self.assertEqual(
            [node.id for _, node in self.graph.neighbors(
                suggestions[0].id, edge_type="decides", direction="out")],
            [idea.id])
        self.assertEqual(payload["authority_sha"], "e" * 40)
        self.assertEqual(payload["evidence"], [
            {"kind": "commit", "sha": "a" * 40},
            {"kind": "path", "path": "agentos/queue_groom.py"}])
        self.assertEqual(payload["options"], ["retire", "keep"])
        self.assertEqual(self.head(idea.id).id, idea.id)
        self.assertEqual(len(self.groom_receipts()[0]["suggested"]), 1)
        self.assertEqual(
            ("authority", "/repo") in probe.calls, True)

        self.service._run_queue_auto_groom()

        self.assertEqual(len(self.open_suggestions()), 1)
        self.assertEqual(len(self.graph.nodes_of_type(
            "Decision", limit=1000)), 1)

    def test_lone_contextual_path_is_deferred_and_deduplicated(self):
        idea = self.idea(
            "Investigate agentos/queue_groom.py after changes around "
            "agentos/queue_groom.py")
        self.install_probe(FakeProbe(paths={"agentos/queue_groom.py"}))

        self.service._run_queue_auto_groom()

        self.assertEqual(self.open_suggestions(), [])
        deferred = self.groom_receipts()[0]["deferred"]
        self.assertEqual([item["idea_id"] for item in deferred], [idea.id])
        self.assertIn("missing idea-bound evidence", deferred[0]["reason"])
        self.assertEqual(deferred[0]["evidence"], [
            {"kind": "path", "path": "agentos/queue_groom.py"}])

    def test_two_post_queue_paths_without_idea_binding_defer_without_decision(self):
        idea = self.idea(
            "Investigate agentos/queue_groom.py with agentos/service.py")
        self.install_probe(FakeProbe(paths={
            "agentos/queue_groom.py", "agentos/service.py",
        }))

        self.service._run_queue_auto_groom()

        self.assertEqual(self.graph.nodes_of_type("Decision", limit=1000), [])
        self.assertEqual(self.head(idea.id).id, idea.id)
        receipt = self.groom_receipts()[0]
        self.assertEqual(receipt["suggested"], [])
        deferred = receipt["deferred"]
        self.assertEqual([item["idea_id"] for item in deferred], [idea.id])
        self.assertIn("missing idea-bound evidence", deferred[0]["reason"])
        self.assertEqual(deferred[0]["evidence"], [
            {"kind": "path", "path": "agentos/queue_groom.py"},
            {"kind": "path", "path": "agentos/service.py"},
        ])

    def test_primary_parent_directory_without_idea_binding_is_deferred(self):
        idea = self.idea(
            "Primary deliverable: agentos/retirement/. Investigate "
            "agentos/retirement/probe.py")
        self.install_probe(FakeProbe(
            paths={"agentos/retirement/probe.py"}))

        self.service._run_queue_auto_groom()

        self.assertEqual(self.open_suggestions(), [])
        deferred = self.groom_receipts()[0]["deferred"]
        self.assertEqual([item["idea_id"] for item in deferred], [idea.id])
        self.assertIn("missing idea-bound evidence", deferred[0]["reason"])

    def test_symbol_creation_and_context_without_idea_binding_are_deferred(self):
        specific = self.idea("Will implement MissionService.retirement_probe")
        contextual = self.idea("Tune retries around MissionService.run")
        self.install_probe(FakeProbe(symbols={
            "MissionService.retirement_probe", "MissionService.run",
        }))

        self.service._run_queue_auto_groom()

        self.assertEqual(self.open_suggestions(), [])
        deferred = self.groom_receipts()[0]["deferred"]
        self.assertEqual({item["idea_id"] for item in deferred},
                         {specific.id, contextual.id})
        for item in deferred:
            self.assertIn("missing idea-bound evidence", item["reason"])
            self.assertEqual(item["evidence"][0]["kind"], "symbol")

    def test_pre_queue_activity_cannot_make_primary_path_specific(self):
        idea = self.idea("Primary deliverable: agentos/retirement_probe.py")
        self.install_probe(FakeProbe(
            stale_paths={"agentos/retirement_probe.py"}))

        self.service._run_queue_auto_groom()

        self.assertEqual(self.open_suggestions(), [])
        self.assertEqual(self.groom_receipts()[0]["suggested"], [])
        deferred = self.groom_receipts()[0]["deferred"]
        self.assertEqual(deferred[0]["idea_id"], idea.id)
        self.assertIn("missing idea-bound evidence", deferred[0]["reason"])
        self.assertEqual(deferred[0]["evidence"], [])

    def test_new_evidence_collapses_open_lifecycle_prompts_to_one(self):
        idea = self.idea(
            "Primary deliverable: agentos/queue_groom.py; also inspect "
            "docs/OPERATIONS.md")
        self.install_probe(FakeProbe(
            idea_commits={idea.id: "a" * 40},
            paths={"agentos/queue_groom.py"}))
        self.service._run_queue_auto_groom()
        first = self.open_suggestions()[0]

        self.install_probe(FakeProbe(
            idea_commits={idea.id: "a" * 40},
            paths={"agentos/queue_groom.py", "docs/OPERATIONS.md"}))
        self.service._run_queue_auto_groom()

        self.assertEqual([node.id for node in self.open_suggestions()], [first.id])
        decisions = [
            node for node in self.graph.nodes_of_type("Decision", limit=1000)
            if node.payload.get("kind") == "queue_groom_retirement"
        ]
        self.assertEqual(len(decisions), 1)

    def test_existing_duplicate_prompts_are_withdrawn_append_only(self):
        idea = self.idea("Primary deliverable: agentos/queue_groom.py")
        for suffix in ("one", "two", "three"):
            decision = self.graph.put_node("Decision", {
                "kind": "queue_groom_retirement",
                "suggestion_key": suffix,
                "idea_id": idea.id,
                "title": "Retire queued idea?",
                "question": "Retire it?",
                "options": ["retire", "keep"],
            }, {"creator": "agentos"})
            self.graph.put_edge(decision.id, idea.id, "decides")
        newest = max(self.open_suggestions(), key=lambda node: node.id)
        self.install_probe(FakeProbe(
            idea_commits={idea.id: "a" * 40},
            paths={"agentos/queue_groom.py"}))

        self.service._run_queue_auto_groom()

        self.assertEqual(
            [node.id for node in self.open_suggestions()], [newest.id])
        withdrawn = [
            node for node in self.graph.nodes_of_type("Answer", limit=1000)
            if node.payload.get("choice") == "withdrawn"
        ]
        self.assertEqual(len(withdrawn), 2)

    def test_symbol_and_pr_evidence_shapes(self):
        idea = self.idea(
            "Follow up on PR #42 by wiring MissionService.run retries")
        probe = FakeProbe(
            symbols={"MissionService.run"},
            pr_commits={(42, idea.id): "f" * 40})
        self.install_probe(probe)

        self.service._run_queue_auto_groom()

        payload = self.open_suggestions()[0].payload
        self.assertEqual(payload["evidence"], [
            {"kind": "pull_request", "pr": 42, "merge_commit": "f" * 40},
            {"kind": "symbol", "symbol": "MissionService.run"},
        ])

    def test_preexisting_unchanged_artifacts_are_not_delivery_evidence(self):
        """Files and symbols an idea names while DESCRIBING its gap must
        not prompt the owner: 2026-08-25 and 2026-08-26 each produced four
        spurious retirement Decisions from mere existence at origin/main."""
        idea = self.idea("Fix the sweep in agentos/queue_groom.py near "
                         "MissionService.run")
        probe = FakeProbe(
            stale_paths={"agentos/queue_groom.py"},
            stale_symbols={"MissionService.run"})
        self.install_probe(probe)

        self.service._run_queue_auto_groom()

        self.assertEqual(self.open_suggestions(), [])
        self.assertEqual(self.groom_receipts()[0]["suggested"], [])
        # the probe received the idea's queue time to judge staleness
        path_call = next(c for c in probe.calls if c[0] == "path")
        self.assertEqual(path_call[3], self.head(idea.id).created_at)

    def test_pr_lineage_survives_while_stale_artifacts_drop_out(self):
        idea = self.idea("Follow up on PR #42 in agentos/queue_groom.py")
        self.install_probe(FakeProbe(
            stale_paths={"agentos/queue_groom.py"},
            pr_commits={(42, idea.id): "f" * 40}))

        self.service._run_queue_auto_groom()

        payload = self.open_suggestions()[0].payload
        self.assertEqual(payload["evidence"], [
            {"kind": "pull_request", "pr": 42, "merge_commit": "f" * 40}])

    def test_process_registry_paths_are_never_delivery_artifacts(self):
        """Idea boilerplate names tests/gate_manifest.json ('append the
        module to the registry') and the ratchet baselines; every merge
        touches them, so alone they must never prompt the owner — one
        sweep raised six spurious retirement prompts this way after an
        unrelated merge appended a lane entry (2026-08-27)."""
        found = queue_groom.extract_delivery_artifacts(
            "Append the module to tests/gate_manifest.json and re-record "
            "tools/slopcheck_baselines.json; deliver agentos/new_thing.py")
        self.assertEqual(found["paths"], ["agentos/new_thing.py"])

    def test_shared_registry_symbol_is_never_delivery_evidence(self):
        idea = self.idea(
            "Update verification_preflight.hazardous_test_modules")
        self.install_probe(FakeProbe(
            symbols={"verification_preflight.hazardous_test_modules"}))

        self.service._run_queue_auto_groom()

        self.assertEqual(self.open_suggestions(), [])
        self.assertEqual(self.groom_receipts()[0]["suggested"], [])

    def test_standalone_python_symbols_are_extracted(self):
        """CamelCase and underscore-prefixed snake identifiers are
        conservative symbol evidence (reviewer blocker, round 7)."""
        found = queue_groom.extract_delivery_artifacts(
            "Move `OriginMainProbe` and _run_queue_auto_groom over")
        self.assertIn("OriginMainProbe", found["symbols"])
        self.assertIn("_run_queue_auto_groom", found["symbols"])
        prose = queue_groom.extract_delivery_artifacts(
            "Move the probe and the sweep helper over")
        self.assertEqual(prose["symbols"], [])

    def test_pr_number_without_idea_binding_is_not_evidence(self):
        self.idea("Follow up on PR #42 later")
        probe = FakeProbe()  # no bound merge commit
        self.install_probe(probe)

        self.service._run_queue_auto_groom()

        self.assertEqual(self.open_suggestions(), [])
        self.assertEqual(self.groom_receipts()[0]["suggested"], [])

    def test_probe_unavailable_defers_without_mutating(self):
        idea = self.idea("Add the helper in agentos/queue_groom.py")
        self.install_probe(FakeProbe(fail=True))

        self.service._run_queue_auto_groom()

        self.assertEqual(self.head(idea.id).id, idea.id)
        self.assertEqual(self.open_suggestions(), [])
        deferred = self.groom_receipts()[0]["deferred"]
        self.assertEqual([item["idea_id"] for item in deferred], [idea.id])
        self.assertIn("unavailable", deferred[0]["reason"])

    def test_probe_budget_bound_defers_the_overflow(self):
        idea = self.idea("Primary deliverable: agentos/queue_groom.py")
        self.idea("Extend the helper in agentos/service.py")
        pass_data = self.groom_inputs()[1]
        probe = FakeProbe(idea_commits={idea.id: "a" * 40},
                          paths={"agentos/queue_groom.py",
                                 "agentos/service.py"})

        findings = queue_groom.delivery_suggestion_findings(
            pass_data, probe=probe, max_probes=2)

        self.assertEqual(len(findings["suggest"]), 1)
        self.assertEqual(len(findings["defer"]), 1)
        self.assertEqual(findings["defer"][0]["reason"],
                         "probe budget exhausted")
        self.assertEqual([call[0] for call in probe.calls],
                         ["authority", "commit"])

    def test_idea_commit_without_named_artifacts_qualifies(self):
        idea = self.idea("Improve the queue sweep")
        self.install_probe(FakeProbe(idea_commits={idea.id: "a" * 40}))

        self.service._run_queue_auto_groom()

        self.assertEqual(self.open_suggestions()[0].payload["evidence"], [
            {"kind": "commit", "sha": "a" * 40}])

    def test_partial_probes_keep_context_and_require_idea_binding(self):
        idea = self.idea("Inspect agentos/first.py and agentos/second.py")
        pass_data = self.groom_inputs()[1]
        for bound, failure in ((True, "budget"), (True, "unavailable"),
                               (False, "budget"), (False, "unavailable")):
            with self.subTest(bound=bound, failure=failure):
                probe = FakeProbe(
                    idea_commits={idea.id: "a" * 40} if bound else {},
                    paths={"agentos/first.py", "agentos/second.py"})
                if failure == "unavailable":
                    probe.path_delivered = mock.Mock(side_effect=[
                        True, queue_groom.ProbeUnavailable("git log failed")])
                findings = queue_groom.delivery_suggestion_findings(
                    pass_data, probe=probe,
                    max_probes=3 if failure == "budget" else 4)

                context = [{"kind": "path", "path": "agentos/first.py"}]
                if bound:
                    self.assertEqual(findings["defer"], [])
                    self.assertEqual(findings["suggest"][0]["evidence"], [
                        {"kind": "commit", "sha": "a" * 40}, *context])
                else:
                    self.assertEqual(findings["suggest"], [])
                    deferred = findings["defer"][0]
                    self.assertIn("missing idea-bound evidence", deferred["reason"])
                    self.assertEqual(deferred["evidence"], context)

    def test_primary_path_without_idea_binding_is_deferred(self):
        idea = self.idea("Primary deliverable: agentos/queue_groom.py")
        self.install_probe(FakeProbe(paths={"agentos/queue_groom.py"}))

        self.service._run_queue_auto_groom()

        self.assertEqual(self.open_suggestions(), [])
        deferred = self.groom_receipts()[0]["deferred"]
        self.assertEqual([item["idea_id"] for item in deferred], [idea.id])
        self.assertIn("missing idea-bound evidence", deferred[0]["reason"])
        self.assertEqual(deferred[0]["evidence"], [
            {"kind": "path", "path": "agentos/queue_groom.py"}])

    def test_retire_answer_retires_with_the_cited_evidence(self):
        idea = self.idea("Primary deliverable: agentos/queue_groom.py")
        self.install_probe(FakeProbe(
            idea_commits={idea.id: "a" * 40},
            paths={"agentos/queue_groom.py"}))
        self.service._run_queue_auto_groom()
        decision = self.open_suggestions()[0]

        result = self.service.answer_decision(
            decision_id=decision.id, choice="retire", approver="brian")

        self.assertEqual(result["choice"], "retire")
        retired = self.head(idea.id)
        self.assertEqual(retired.payload["status"], "retired")
        reason = retired.payload["retirement_reason"]
        self.assertIn(decision.id, reason)
        self.assertIn("e" * 40, reason)
        self.assertIn("agentos/queue_groom.py", reason)
        self.assertEqual(self.open_suggestions(), [])

    def test_failed_retirement_rolls_the_answer_back(self):
        """Answer and retirement are one transaction: a retire that fails
        leaves the Decision unanswered and retryable instead of stranding a
        permanently-answered Decision over a queued idea (reviewer blocker,
        round 6)."""
        idea = self.idea("Primary deliverable: agentos/queue_groom.py")
        self.install_probe(FakeProbe(
            idea_commits={idea.id: "a" * 40},
            paths={"agentos/queue_groom.py"}))
        self.service._run_queue_auto_groom()
        decision = self.open_suggestions()[0]

        from agentos.service import ServiceError
        with mock.patch(
                "agentos.storage.groom_retirement.retire_current",
                side_effect=ServiceError("idea.planning_active")):
            with self.assertRaises(ServiceError):
                self.service.answer_decision(
                    decision_id=decision.id, choice="retire",
                    approver="brian")

        self.assertEqual(self.head(idea.id).payload["status"], "queued")
        self.assertEqual(len(self.open_suggestions()), 1)
        result = self.service.answer_decision(
            decision_id=decision.id, choice="retire", approver="brian")
        self.assertEqual(result["choice"], "retire")
        self.assertEqual(self.head(idea.id).payload["status"], "retired")

    def test_keep_suppression_survives_origin_main_movement(self):
        """The dedupe key excludes the authority commit: unchanged evidence
        never re-prompts after origin/main advances (reviewer blocker,
        round 8)."""
        self.assertEqual(
            queue_groom.suggestion_key("01X", [{"kind": "path",
                                                "path": "a.py"}]),
            queue_groom.suggestion_key("01X", [{"kind": "path",
                                                "path": "a.py"}]))
        idea = self.idea("Primary deliverable: agentos/queue_groom.py")
        self.install_probe(FakeProbe(
            idea_commits={idea.id: "a" * 40},
            paths={"agentos/queue_groom.py"}))
        self.service._run_queue_auto_groom()
        decision = self.open_suggestions()[0]
        self.service.answer_decision(
            decision_id=decision.id, choice="keep", approver="brian")
        # origin/main advances: a fresh probe observes a NEW authority.
        self.install_probe(FakeProbe(
            idea_commits={idea.id: "a" * 40},
            paths={"agentos/queue_groom.py"}, authority="f" * 40))
        self.service._run_queue_auto_groom()
        self.assertEqual(self.open_suggestions(), [])
        self.assertEqual(self.head(idea.id).payload["status"], "queued")

    def test_top_level_files_and_backtick_snake_symbols_extract(self):
        """README.md-style names and code-formatted public snake symbols
        are explicit artifacts (reviewer blocker, round 8)."""
        found = queue_groom.extract_delivery_artifacts(
            "Update README.md and expose `plan_test_impact` for callers")
        self.assertIn("README.md", found["paths"])
        self.assertIn("plan_test_impact", found["symbols"])
        nested = queue_groom.extract_delivery_artifacts(
            "Touch agentos/queue_groom.py only")
        self.assertIn("agentos/queue_groom.py", nested["paths"])
        self.assertNotIn("queue_groom.py", nested["paths"])
        prose = queue_groom.extract_delivery_artifacts(
            "the main branch and the test plan")
        self.assertEqual(prose["symbols"], [])

    def test_keep_answer_leaves_queued_and_prevents_reprompt(self):
        idea = self.idea("Primary deliverable: agentos/queue_groom.py")
        self.install_probe(FakeProbe(
            idea_commits={idea.id: "a" * 40},
            paths={"agentos/queue_groom.py"}))
        self.service._run_queue_auto_groom()
        decision = self.open_suggestions()[0]

        result = self.service.answer_decision(
            decision_id=decision.id, choice="keep", approver="brian")

        self.assertEqual(result["choice"], "keep")
        self.assertEqual(self.head(idea.id).id, idea.id)
        self.assertEqual(self.head(idea.id).payload["status"], "queued")

        self.service._run_queue_auto_groom()

        self.assertEqual(self.open_suggestions(), [])
        self.assertEqual(len(self.graph.nodes_of_type(
            "Decision", limit=1000)), 1)

    def test_suggestion_recheck_excludes_planning_claimed_idea(self):
        """A Conversation claim recorded after load_idea_pass is rechecked
        in the raiser's own transaction (reviewer blocker, round 7)."""
        idea = self.idea("Primary deliverable: agentos/queue_groom.py")
        conversation = self.graph.put_node(
            "Conversation", {"turns": []}, {"creator": "test"})
        self.graph.put_edge(conversation.id, idea.id, "derived_from")
        evidence = [{"kind": "path", "path": "agentos/queue_groom.py"}]
        finding = {
            "idea_id": idea.id,
            "suggestion_key": queue_groom.suggestion_key(idea.id, evidence),
            "authority_sha": "e" * 40,
            "evidence": evidence,
        }
        summary = {"retired": [], "suggested": [], "deferred": [],
                   "kept": [], "withdrawn": [], "degraded": []}
        self.assertFalse(
            self.service._raise_retirement_suggestion(finding, summary))
        self.assertEqual(self.open_suggestions(), [])

    def test_suggestion_race_with_concurrent_retirement_is_skipped(self):
        idea = self.idea("Primary deliverable: agentos/queue_groom.py")
        probe = FakeProbe(
            idea_commits={idea.id: "a" * 40},
            paths={"agentos/queue_groom.py"})
        self.install_probe(probe)
        real = queue_groom.delivery_suggestion_findings

        def find_then_race(pass_data, *, probe, max_probes=0):
            findings = real(pass_data, probe=probe)
            self.service.retire_idea(idea.id, "concurrent retirement")
            return findings

        with mock.patch(
            "agentos.service.queue_groom.delivery_suggestion_findings",
            side_effect=find_then_race,
        ):
            self.service._run_queue_auto_groom()

        self.assertEqual(self.head(idea.id).payload["retirement_reason"],
                         "concurrent retirement")
        self.assertEqual(self.graph.nodes_of_type(
            "Decision", limit=1000), [])

    def batch_decisions(self, *, open_only=True):
        decisions = [
            node for node in self.graph.nodes_of_type(
                "Decision", limit=1000)
            if node.payload.get("kind") == "queue_groom_retirement_batch"
        ]
        if open_only:
            decisions = [
                node for node in decisions if not self.graph.neighbors(
                    node.id, edge_type="answers", direction="in")]
        return decisions

    def batch_pair(self, *, root="/repo"):
        first = self.idea(
            "Primary deliverable: agentos/first_batch.py; also inspect "
            "docs/first_batch.md", repository_root=root)
        second = self.idea(
            "Primary deliverable: agentos/second_batch.py; also inspect "
            "docs/second_batch.md", repository_root=root)
        return first, second

    def test_same_repository_candidates_coalesce_with_shared_card_fields(self):
        first, second = self.batch_pair()
        self.install_probe(FakeProbe(
            idea_commits={first.id: "a" * 40, second.id: "b" * 40},
            paths={"agentos/first_batch.py", "agentos/second_batch.py"}))

        self.service._run_queue_auto_groom()

        self.assertEqual(self.open_suggestions(), [])
        batch = self.batch_decisions()[0]
        payload = batch.payload
        self.assertEqual(payload["options"], ["retire_all", "keep_all"])
        self.assertEqual(set(payload["option_effects"]),
                         {"retire_all", "keep_all"})
        self.assertEqual(payload["default"], "none")
        self.assertIn("no retirement happens automatically",
                      payload["consequence_if_ignored"])
        self.assertEqual(
            [item["idea_id"] for item in payload["candidates"]],
            sorted([first.id, second.id]))
        for item in payload["candidates"]:
            self.assertEqual(item["match_type"], "delivery")
            self.assertEqual(item["proposed_retirement"], "retire")
            for field in ("title", "age", "evidence",
                          "outcome_fingerprint"):
                self.assertTrue(item[field])
                rendered = (json.dumps(item[field], sort_keys=True)
                            if field == "evidence" else str(item[field]))
                self.assertIn(rendered, payload["question"])
        targets = {node.id for _, node in self.graph.neighbors(
            batch.id, edge_type="decides", direction="out")}
        self.assertEqual(targets, {first.id, second.id})

    def test_single_candidate_uses_legacy_per_idea_decision(self):
        idea = self.idea("Primary deliverable: agentos/only_batch.py")
        self.install_probe(FakeProbe(
            idea_commits={idea.id: "a" * 40},
            paths={"agentos/only_batch.py"}))

        self.service._run_queue_auto_groom()

        self.assertEqual(self.batch_decisions(), [])
        self.assertEqual(self.open_suggestions()[0].payload["idea_id"], idea.id)

    def test_retire_all_attributes_answer_and_each_retirement(self):
        first, second = self.batch_pair()
        self.install_probe(FakeProbe(
            idea_commits={first.id: "a" * 40, second.id: "b" * 40},
            paths={"agentos/first_batch.py", "agentos/second_batch.py"}))
        self.service._run_queue_auto_groom()
        batch = self.batch_decisions()[0]

        result = self.service.answer_decision(
            decision_id=batch.id, choice="retire_all", approver="brian")

        self.assertEqual(result["choice"], "retire_all")
        self.assertEqual(
            {item["idea_id"] for item in result["candidate_results"]},
            {first.id, second.id})
        self.assertEqual(
            {item["result"] for item in result["candidate_results"]},
            {"retired"})
        for idea in (first, second):
            retired = self.head(idea.id)
            self.assertEqual(retired.payload["status"], "retired")
            self.assertIn(batch.id, retired.payload["retirement_reason"])
        answers = [node for _, node in self.graph.neighbors(
            batch.id, edge_type="answers", direction="in")]
        self.assertEqual(len(answers), 1)
        self.assertEqual(len(answers[0].payload["candidate_results"]), 2)

    def test_retire_all_stale_member_rolls_back_whole_answer(self):
        first, second = self.batch_pair()
        self.install_probe(FakeProbe(
            idea_commits={first.id: "a" * 40, second.id: "b" * 40},
            paths={"agentos/first_batch.py", "agentos/second_batch.py"}))
        self.service._run_queue_auto_groom()
        batch = self.batch_decisions()[0]
        newer = self.idea("Primary deliverable: agentos/new_second.py")
        self.graph.put_edge(newer.id, second.id, "supersedes")

        from agentos.service import ServiceError
        with self.assertRaises(ServiceError) as caught:
            self.service.answer_decision(
                decision_id=batch.id, choice="retire_all", approver="brian")

        self.assertEqual(caught.exception.code,
                         "queue_groom_retirement_batch.stale_cohort")
        self.assertEqual(self.head(first.id).id, first.id)
        self.assertEqual(self.head(first.id).payload["status"], "queued")
        self.assertEqual(self.graph.neighbors(
            batch.id, edge_type="answers", direction="in"), [])

    def test_keep_all_records_each_keep_then_uses_legacy_fallback(self):
        first, second = self.batch_pair()
        self.install_probe(FakeProbe(
            idea_commits={first.id: "a" * 40, second.id: "b" * 40},
            paths={"agentos/first_batch.py", "agentos/second_batch.py"}))
        self.service._run_queue_auto_groom()
        batch = self.batch_decisions()[0]

        result = self.service.answer_decision(
            decision_id=batch.id, choice="keep_all", approver="brian")

        self.assertEqual(
            {(item["idea_id"], item["result"])
             for item in result["candidate_results"]},
            {(first.id, "kept"), (second.id, "kept")})
        self.assertEqual(self.head(first.id).payload["status"], "queued")
        self.assertEqual(self.head(second.id).payload["status"], "queued")
        self.service._run_queue_auto_groom()
        self.assertEqual(self.batch_decisions(), [])
        self.assertEqual(
            {node.payload["idea_id"] for node in self.open_suggestions()},
            {first.id, second.id})

    def test_restart_does_not_duplicate_open_batch(self):
        first, second = self.batch_pair()
        probe = FakeProbe(
            idea_commits={first.id: "a" * 40, second.id: "b" * 40},
            paths={"agentos/first_batch.py", "agentos/second_batch.py"})
        self.install_probe(probe)
        self.service._run_queue_auto_groom()
        first_id = self.batch_decisions()[0].id

        restarted = self.make_service()
        restarted._queue_groom_probe = lambda: probe
        restarted._run_queue_auto_groom()

        self.assertEqual([node.id for node in self.batch_decisions()],
                         [first_id])

    def test_changed_evidence_reenters_after_resolved_fingerprints(self):
        first, second = self.batch_pair()
        initial = {
            "agentos/first_batch.py", "agentos/second_batch.py",
        }
        self.install_probe(FakeProbe(
            idea_commits={first.id: "a" * 40, second.id: "b" * 40},
            paths=initial))
        self.service._run_queue_auto_groom()
        old_batch = self.batch_decisions()[0]
        old_fingerprints = {
            item["outcome_fingerprint"]
            for item in old_batch.payload["candidates"]}
        self.service.answer_decision(
            decision_id=old_batch.id, choice="keep_all", approver="brian")
        self.service._run_queue_auto_groom()
        for decision in list(self.open_suggestions()):
            self.service.answer_decision(
                decision_id=decision.id, choice="keep", approver="brian")

        self.install_probe(FakeProbe(
            idea_commits={first.id: "a" * 40, second.id: "b" * 40},
            paths=initial | {"docs/first_batch.md", "docs/second_batch.md"}))
        self.service._run_queue_auto_groom()

        new_batch = self.batch_decisions()[0]
        self.assertTrue(old_fingerprints.isdisjoint({
            item["outcome_fingerprint"]
            for item in new_batch.payload["candidates"]}))

    def test_repository_isolation_never_crosses_batch_boundary(self):
        first = self.idea("Primary deliverable: agentos/repo_a.py",
                          repository_root="/repo-a")
        second = self.idea("Primary deliverable: agentos/repo_b.py",
                           repository_root="/repo-b")
        self.install_probe(FakeProbe(
            idea_commits={first.id: "a" * 40, second.id: "b" * 40},
            paths={"agentos/repo_a.py", "agentos/repo_b.py"}))

        self.service._run_queue_auto_groom()

        self.assertEqual(self.batch_decisions(), [])
        self.assertEqual(len(self.open_suggestions()), 2)

    def test_stale_open_batch_is_withdrawn_and_replaced_append_only(self):
        first, second = self.batch_pair()
        self.install_probe(FakeProbe(
            idea_commits={first.id: "a" * 40, second.id: "b" * 40},
            paths={"agentos/first_batch.py", "agentos/second_batch.py"}))
        self.service._run_queue_auto_groom()
        stale = self.batch_decisions()[0]
        newer = self.idea(
            "Primary deliverable: agentos/first_batch.py; also inspect "
            "docs/first_batch.md")
        self.graph.put_edge(newer.id, first.id, "supersedes")
        self.install_probe(FakeProbe(
            idea_commits={newer.id: "a" * 40, second.id: "b" * 40},
            paths={"agentos/first_batch.py", "agentos/second_batch.py"}))

        self.service._run_queue_auto_groom()

        answer = self.graph.neighbors(
            stale.id, edge_type="answers", direction="in")[0][1]
        self.assertEqual(answer.payload["choice"], "withdrawn")
        replacement = self.batch_decisions()[0]
        self.assertNotEqual(replacement.id, stale.id)
        self.assertIn(newer.id, {
            item["idea_id"] for item in replacement.payload["candidates"]})

    def test_empty_cohort_raises_no_decision(self):
        self.install_probe(FakeProbe())

        self.service._run_queue_auto_groom()

        self.assertEqual(self.batch_decisions(), [])
        self.assertEqual(self.open_suggestions(), [])


class QueueGroomLatestStateTest(NativeGraphCase):
    """Unchanged observations move one heartbeat row; changed ones append history."""

    T0, T1, T2 = "2026-11-26T01:00:00Z", "2026-11-26T01:03:00Z", "2026-11-26T01:06:00Z"

    @staticmethod
    def outcome(**changed):
        return {**{field: [] for field in groom_bookkeeping.FIELDS | groom_bookkeeping.OPTIONAL_FIELDS}, **changed}

    def journal_rows(self):
        return self.admin.execute(
            "SELECT count(*) FROM agentos.journal WHERE workspace_id=%s AND kind=%s",
            (self.scope.workspace, groom_bookkeeping.KIND)).fetchone()[0]

    def receipts(self):
        return [node.id for node in self.graph.iter_type(
            "Receipt", newest_first=False, payload={"effect": "queue_groom_sweep"})]

    def verify(self):
        with self.admin.transaction():
            return groom_bookkeeping.verify(self.admin, self.scope.workspace)

    def legacy_record(self, outcome, observed_at, *, version_skip=0):
        """What record() wrote before version 39: a journal row for every observation."""
        observation = groom_bookkeeping._observation(outcome, observed_at)
        with self.graph.transaction() as tx:
            previous = groom_bookkeeping._latest(tx.conn, self.scope, self.project)
            changed = previous is None or previous["fingerprint"] != observation["fingerprint"]
            receipt_id = tx.put_node("Receipt", {
                "effect": "queue_groom_sweep", "at": observed_at, "fingerprint": observation["fingerprint"],
                **observation["outcome"]}, {"creator": "agentos"}).id if changed else previous["receipt_id"]
            groom_bookkeeping.append(
                tx.conn, self.scope, self.project, stream=f"queue-groom:{self.project}",
                version=previous["version"] + 1 + version_skip if previous else 0, kind=groom_bookkeeping.KIND,
                payload={**observation, "receipt_id": receipt_id, "changed": changed})

    def test_unchanged_observation_moves_only_the_heartbeat(self):
        record = groom_bookkeeping.record
        first = record(self.graph, self.outcome(), self.T0)
        self.assertEqual((first["changed"], first["version"], self.journal_rows()), (True, 0, 1))
        second = record(self.graph, self.outcome(), self.T1)
        self.assertEqual((second["changed"], second["version"], self.journal_rows()), (False, 1, 1))
        self.assertEqual((second["receipt_id"], second["source_position"]),
                         (first["receipt_id"], first["source_position"]))
        latest = groom_bookkeeping.latest(self.graph)
        self.assertEqual(latest, second)
        self.assertEqual(set(latest), {"observed_at", "outcome", "fingerprint", "receipt_id", "changed",
                                       "version", "source_position"})
        self.assertEqual(groom_bookkeeping.latest(self.reader_graph()), second)
        degraded = self.outcome(degraded=[{"stage": "load", "reason": "fixture"}])
        third = record(self.graph, degraded, self.T2)
        self.assertEqual((third["changed"], third["version"], self.journal_rows()), (True, 2, 2))
        self.assertGreater(third["source_position"], first["source_position"])
        self.assertEqual(self.receipts(), [first["receipt_id"], third["receipt_id"]])
        self.assertEqual(groom_bookkeeping.latest(self.graph), third)
        self.assertEqual(self.verify(), {"equal": True, "projects": 1, "observations": 2,
                                         "changed_receipts": 2, "heartbeats": 1})

    def test_only_a_changed_observation_waits_for_the_commit_order_lock(self):
        from concurrent.futures import ThreadPoolExecutor, TimeoutError as Pending
        record = groom_bookkeeping.record
        record(self.graph, self.outcome(), self.T0)
        changed = self.outcome(kept=[{"idea_id": "kept"}])
        with ThreadPoolExecutor(max_workers=2) as pool:
            with self.admin.transaction():
                self.admin.execute("SELECT 1 FROM agentos.journal_heads WHERE workspace_id=%s FOR UPDATE",
                                   (self.scope.workspace,))
                self.assertFalse(pool.submit(record, self.graph, self.outcome(), self.T1).result(timeout=10)["changed"])
                waiting = pool.submit(record, self.graph, changed, self.T2)
                with self.assertRaises(Pending):
                    waiting.result(timeout=1)
            self.assertTrue(waiting.result(timeout=10)["changed"])
        self.assertEqual(groom_bookkeeping.latest(self.graph)["version"], 2)

    def test_history_written_before_version_39_still_verifies_and_continues(self):
        record, kept = groom_bookkeeping.record, self.outcome(kept=[{"idea_id": "kept"}])
        self.legacy_record(self.outcome(), self.T0)
        self.legacy_record(self.outcome(), self.T1)
        self.legacy_record(kept, self.T2)
        self.assertEqual(self.verify()["observations"], 3)
        self.assertEqual(self.verify()["heartbeats"], 0)
        legacy = groom_bookkeeping.latest(self.graph)
        self.assertEqual((legacy["version"], legacy["changed"]), (2, True))
        # The first unchanged observation creates the heartbeat under the lock; later ones skip it.
        for version in (3, 4):
            observed = record(self.graph, kept, self.T2)
            self.assertEqual((observed["changed"], observed["version"]), (False, version))
            self.assertEqual(observed["source_position"], legacy["source_position"])
        self.assertEqual(self.journal_rows(), 3)
        changed = record(self.graph, self.outcome(), self.T2)
        self.assertEqual((changed["changed"], changed["version"], self.journal_rows()), (True, 5, 4))
        self.assertEqual(self.verify(), {"equal": True, "projects": 1, "observations": 4,
                                         "changed_receipts": 3, "heartbeats": 1})

    def test_recovery_refuses_heartbeat_drift_and_unchanged_version_gaps(self):
        record = groom_bookkeeping.record
        record(self.graph, self.outcome(), self.T0)
        record(self.graph, self.outcome(), self.T1)
        # Another real journal position, so the foreign key still holds.
        other_position = self.admin.execute("SELECT min(position) FROM agentos.journal WHERE workspace_id=%s",
                                            (self.scope.workspace,)).fetchone()[0]
        for column, value in (("fingerprint", "drifted"), ("receipt_id", "other"), ("version", 0),
                              ("source_position", other_position), ("observed_at", "not a time")):
            with self.subTest(column=column), self.admin.transaction():
                self.admin.execute("SAVEPOINT drift")
                try:
                    self.admin.execute(f"UPDATE agentos.queue_groom_heartbeat SET {column}=%s WHERE workspace_id=%s",
                                       (value, self.scope.workspace))
                    with self.assertRaises((StorageError, ValueError)):
                        groom_bookkeeping.verify(self.admin, self.scope.workspace)
                finally:
                    self.admin.execute("ROLLBACK TO SAVEPOINT drift")
        # A heartbeat with no history names nothing.
        with self.admin.transaction():
            self.admin.execute("SAVEPOINT orphan")
            self.admin.execute("UPDATE agentos.queue_groom_heartbeat SET project_id=%s WHERE workspace_id=%s",
                               (self.private, self.scope.workspace))
            with self.assertRaisesRegex(StorageError, "queue_groom_heartbeat_mismatch"):
                groom_bookkeeping.verify(self.admin, self.scope.workspace)
            self.admin.execute("ROLLBACK TO SAVEPOINT orphan")
        self.assertEqual(self.verify()["heartbeats"], 1)
        # Only a changed row may skip the versions of unchanged observations.
        self.legacy_record(self.outcome(), self.T2, version_skip=1)
        with self.assertRaisesRegex(StorageError, "queue_groom_history_mismatch"):
            self.verify()

    def test_latest_and_record_refuse_a_drifted_heartbeat(self):
        groom_bookkeeping.record(self.graph, self.outcome(), self.T0)
        groom_bookkeeping.record(self.graph, self.outcome(), self.T1)
        self.admin.execute("UPDATE agentos.queue_groom_heartbeat SET fingerprint='drifted' WHERE workspace_id=%s",
                           (self.scope.workspace,))
        with self.assertRaisesRegex(StorageError, "queue_groom_history_mismatch"):
            groom_bookkeeping.latest(self.graph)
        # The drifted fingerprint no longer matches, so the next record takes the
        # locked path and refuses instead of writing over the drift.
        with self.assertRaisesRegex(StorageError, "queue_groom_history_mismatch"):
            groom_bookkeeping.record(self.graph, self.outcome(), self.T2)

    def test_reader_cannot_record_or_write_the_heartbeat(self):
        import psycopg
        groom_bookkeeping.record(self.graph, self.outcome(), self.T0)
        reader = self.reader_graph()
        with self.assertRaises(psycopg.errors.InsufficientPrivilege):
            groom_bookkeeping.record(reader, self.outcome(), self.T1)
        with reader.database.transaction(reader.scope) as conn:
            self.assertEqual(conn.execute("UPDATE agentos.queue_groom_heartbeat SET version=9 RETURNING 1").fetchall(), [])
        with self.assertRaises(psycopg.errors.InsufficientPrivilege), \
                reader.database.transaction(reader.scope) as conn:
            conn.execute("DELETE FROM agentos.queue_groom_heartbeat")
        with self.assertRaises(psycopg.errors.InsufficientPrivilege):
            groom_bookkeeping.latest(self.reader_graph(self.private))
        self.assertEqual(groom_bookkeeping.latest(self.graph)["version"], 0)

    def test_rerunning_version_39_keeps_rows_and_access(self):
        from agentos.storage import schema
        groom_bookkeeping.record(self.graph, self.outcome(), self.T0)
        before = groom_bookkeeping.latest(self.graph)
        with self.admin.transaction():
            schema._upgrade_v39(self.admin, "aos_runtime")
        self.assertEqual(groom_bookkeeping.latest(self.graph), before)
        self.assertFalse(groom_bookkeeping.record(self.graph, self.outcome(), self.T1)["changed"])
        self.assertEqual(groom_bookkeeping.latest(self.reader_graph())["version"], 1)

    def test_concurrent_groomers_count_every_observation_once(self):
        from concurrent.futures import ThreadPoolExecutor
        import threading
        record = groom_bookkeeping.record
        record(self.graph, self.outcome(), self.T0)
        outcomes = [self.outcome(), self.outcome(), self.outcome(kept=[{"idea_id": "kept"}])]
        barrier = threading.Barrier(4, timeout=10)

        def groom(index):
            if index < 4:
                barrier.wait()
            return record(self.graph, outcomes[index % len(outcomes)], self.T1)
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(groom, range(24)))
        self.assertEqual(sorted(row["version"] for row in results), list(range(1, 25)))
        changed = [row for row in results if row["changed"]]
        self.assertEqual(len({row["receipt_id"] for row in changed}), len(changed))
        self.assertEqual(self.journal_rows(), 1 + len(changed))
        self.assertEqual(groom_bookkeeping.latest(self.graph)["version"], 24)
        self.assertEqual(self.verify()["observations"], 1 + len(changed))


class OriginMainProbeTest(unittest.TestCase):
    """Bounded origin-truth: the real probe only ever reads origin/main."""

    def run_probe(self, responses):
        if not hasattr(self, "repo"):
            scratch = tempfile.TemporaryDirectory()
            self.addCleanup(scratch.cleanup)
            self.repo = scratch.name
        calls = []

        def runner(argv, **kwargs):
            calls.append(argv)
            command = argv[3]
            rc, stdout = responses.get(command, (0, ""))
            key = tuple(argv[3:])
            rc, stdout = responses.get(key, (rc, stdout))
            return subprocess.CompletedProcess(argv, rc, stdout, "")

        return queue_groom.OriginMainProbe(runner=runner), calls

    def test_authority_is_resolved_once_per_root_per_pass(self):
        sha = "e" * 40
        probe, calls = self.run_probe({
            "fetch": (0, ""),
            "rev-parse": (0, sha + "\n"),
        })
        self.assertEqual(probe.authority(self.repo), sha)
        self.assertEqual(probe.authority(self.repo), sha)
        fetches = [argv for argv in calls if argv[3] == "fetch"]
        self.assertEqual(len(fetches), 1)
        self.assertEqual(fetches[0][:3], ["git", "-C", self.repo])
        self.assertEqual(fetches[0][3:], ["fetch", "origin", "--quiet"])

    def test_fetch_failure_defers_via_probe_unavailable(self):
        probe, _ = self.run_probe({"fetch": (1, "")})
        with self.assertRaises(queue_groom.ProbeUnavailable):
            probe.authority(self.repo)

    def test_unresolvable_ref_defers_via_probe_unavailable(self):
        probe, _ = self.run_probe({"rev-parse": (128, "")})
        with self.assertRaises(queue_groom.ProbeUnavailable):
            probe.authority(self.repo)

    def test_path_absence_and_repo_failure_are_distinct(self):
        sha = "e" * 40
        probe, _ = self.run_probe({
            "fetch": (0, ""),
            "rev-parse": (0, sha + "\n"),
            "ls-tree": (0, ""),
        })
        self.assertFalse(probe.path_exists(self.repo, sha, "gone.py"))
        broken, _ = self.run_probe({
            "fetch": (0, ""),
            "rev-parse": (0, sha + "\n"),
            "ls-tree": (128, ""),
        })
        with self.assertRaises(queue_groom.ProbeUnavailable):
            broken.path_exists(self.repo, sha, "gone.py")

    def test_artifact_probes_name_the_authority_not_the_working_tree(self):
        sha = "e" * 40
        probe, calls = self.run_probe({
            "fetch": (0, ""),
            "rev-parse": (0, sha + "\n"),
            "ls-tree": (0, f"100644 blob {'d' * 40}\tagentos/x.py\n"),
            "grep": (0, f"{sha}:agentos/x.py\n"),
            "log": (0, ""),
        })
        self.assertTrue(probe.path_exists(self.repo, sha, "agentos/x.py"))
        self.assertTrue(probe.symbol_present(self.repo, sha, "X.y"))
        self.assertIsNone(probe.merged_pr_commit(self.repo, sha, 7, "01ABC"))
        ls_tree = next(argv for argv in calls if argv[3] == "ls-tree")
        self.assertEqual(ls_tree[3:], ["ls-tree", sha, "--",
                                       "agentos/x.py"])
        grep = next(argv for argv in calls if argv[3] == "grep")
        self.assertIn(sha, grep)
        self.assertIn("*.py", grep)
        log = next(argv for argv in calls if argv[3] == "log")
        self.assertIn(sha, log)
        self.assertIn(f"-n{queue_groom.LOG_SCAN_LIMIT}", log)

    def test_merged_pr_commit_requires_both_pr_and_idea_binding(self):
        sha = "e" * 40
        merge = "f" * 40
        body = f"{merge}\x00land the fix (#42)\n\nIdea: 01ABC\x1e"
        probe, _ = self.run_probe({
            "log": (0, body),
        })
        self.assertEqual(
            probe.merged_pr_commit(self.repo, sha, 42, "01ABC"), merge)
        self.assertIsNone(probe.merged_pr_commit(self.repo, sha, 42, "01ZZZ"))
        self.assertIsNone(probe.merged_pr_commit(self.repo, sha, 43, "01ABC"))

    def test_grep_error_defers_via_probe_unavailable(self):
        probe, _ = self.run_probe({"grep": (128, "boom")})
        with self.assertRaises(queue_groom.ProbeUnavailable):
            probe.symbol_present(self.repo, "e" * 40, "X.y")

    def test_idea_commit_returns_first_matching_message_within_bounded_log(self):
        authority, first, later = "e" * 40, "a" * 40, "b" * 40
        history = (
            f"{'c' * 40}\x00unrelated change\x1e\n"
            f"{first}\x00Ship the fix\n\nIdea: 01ABC\x1e\n"
            f"{later}\x00Earlier change for 01ABC\x1e")
        probe, calls = self.run_probe({"log": (0, history)})

        self.assertEqual(probe.idea_commit(self.repo, authority, "01ABC"), first)
        self.assertIsNone(probe.idea_commit(self.repo, authority, "01OTHER"))
        self.assertEqual(calls[0][3:], [
            "log", "--format=%H%x00%B%x1e",
            f"-n{queue_groom.LOG_SCAN_LIMIT}", authority])
        broken, _ = self.run_probe({"log": (128, "unreadable history")})
        with self.assertRaises(queue_groom.ProbeUnavailable):
            broken.idea_commit(self.repo, authority, "01ABC")

    def test_delivered_probes_require_post_queue_activity(self):
        """Existence at the authority is necessary but never sufficient:
        the artifact must also appear in a commit after the queue time."""
        sha = "e" * 40
        queued = "2026-08-25T21:16:23.318Z"
        since = "--since=2026-08-25T21:16:23Z"
        probe, calls = self.run_probe({
            "ls-tree": (0, f"100644 blob {'d' * 40}\tagentos/x.py\n"),
            "grep": (0, f"{sha}:agentos/x.py\n"),
            ("log", "-n1", "--format=%H", since, sha,
             "--", "agentos/x.py"): (0, "a" * 40 + "\n"),
            ("log", "-n1", "--format=%H", since, sha,
             "-SX.y", "--", "*.py"): (0, ""),
        })
        self.assertTrue(
            probe.path_delivered(self.repo, sha, "agentos/x.py", queued))
        self.assertFalse(
            probe.symbol_delivered(self.repo, sha, "X.y", queued))
        log_calls = [argv for argv in calls if argv[3] == "log"]
        self.assertEqual(len(log_calls), 2)
        for argv in log_calls:
            self.assertIn(since, argv)

    def test_absent_artifact_short_circuits_without_history_scan(self):
        sha = "e" * 40
        probe, calls = self.run_probe({"ls-tree": (0, "")})
        self.assertFalse(probe.path_delivered(
            self.repo, sha, "gone.py", "2026-08-25T21:16:23.318Z"))
        self.assertEqual([argv for argv in calls if argv[3] == "log"], [])

    def test_unreadable_queue_time_defers_via_probe_unavailable(self):
        sha = "e" * 40
        probe, _ = self.run_probe({
            "ls-tree": (0, f"100644 blob {'d' * 40}\tagentos/x.py\n"),
        })
        with self.assertRaises(queue_groom.ProbeUnavailable):
            probe.path_delivered(self.repo, sha, "agentos/x.py", "garbage")
        with self.assertRaises(queue_groom.ProbeUnavailable):
            probe.path_delivered(self.repo, sha, "agentos/x.py", None)

    def test_history_scan_failure_defers_via_probe_unavailable(self):
        sha = "e" * 40
        probe, _ = self.run_probe({
            "ls-tree": (0, f"100644 blob {'d' * 40}\tagentos/x.py\n"),
            "log": (128, ""),
        })
        with self.assertRaises(queue_groom.ProbeUnavailable):
            probe.path_delivered(
                self.repo, sha, "agentos/x.py", "2026-08-25T21:16:23.318Z")


MAC_ROOT = "/Users/owner/Agent OS Repositories/btmerr/agent-os-v1"


@unittest.skipIf(os.path.isdir(MAC_ROOT), "the Mac-style root exists here")
class MissingRootProbeTest(NativeGraphCase):
    """Ideas recorded on another host read origin/main from the checkout
    registered for the same owner/name slug, never from the missing path."""

    SHA = "e" * 40
    idea = QueueGroomTest.idea
    head = QueueGroomTest.head
    groom_receipts = QueueGroomTest.groom_receipts

    def setUp(self):
        QueueGroomTest.setUp(self)
        self.checkout = self.root / "checkout"
        self.checkout.mkdir()
        self.origin = "git@github.com:btmerr/agent-os-v1.git"
        self.calls: list[list[str]] = []

    def register(self, slug="btmerr/agent-os-v1"):
        (self.root / "repositories.json").write_text(json.dumps({
            "version": 1, "repositories": {f"github.com/{slug}": {
                "slug": slug, "root": str(self.checkout),
                "source": "github", "status": "linked"}}}), encoding="utf-8")
        from agentos.repositories import RepositoryRegistry
        return RepositoryRegistry(self.root)

    def runner(self, argv, **kwargs):
        self.calls.append(argv)
        stdout = {
            "config": self.origin + "\n",
            "rev-parse": self.SHA + "\n",
            "ls-tree": f"100644 blob {'d' * 40}\tagentos/queue_groom.py\n",
            "grep": f"{self.SHA}:agentos/queue_groom.py\n",
            "log": "a" * 40 + "\n",
        }.get(argv[3], "")
        return subprocess.CompletedProcess(argv, 0, stdout, "")

    def probe(self, registry):
        return queue_groom.OriginMainProbe(
            runner=self.runner, registry=registry)

    def assert_only_checkout_reads(self):
        self.assertTrue(self.calls)
        self.assertEqual({tuple(argv[:3]) for argv in self.calls},
                         {("git", "-C", str(self.checkout))})
        configs = [argv for argv in self.calls if argv[3] == "config"]
        self.assertEqual(configs, [["git", "-C", str(self.checkout), "config",
                                    "--get", "remote.origin.url"]])

    def test_every_read_runs_in_the_registered_checkout(self):
        probe = self.probe(self.register())
        queued = "2026-08-25T21:16:23.318Z"
        self.assertEqual(probe.authority(MAC_ROOT), self.SHA)
        self.assertEqual(probe.authority(MAC_ROOT), self.SHA)
        self.assertTrue(probe.path_delivered(
            MAC_ROOT, self.SHA, "agentos/queue_groom.py", queued))
        self.assertTrue(probe.symbol_delivered(
            MAC_ROOT, self.SHA, "OriginMainProbe", queued))
        self.assertIsNone(probe.merged_pr_commit(
            MAC_ROOT, self.SHA, 7, "01ABC"))
        self.assert_only_checkout_reads()
        self.assertEqual(
            [argv[3] for argv in self.calls[:3]],
            ["config", "fetch", "rev-parse"])
        self.assertEqual(
            {argv[3] for argv in self.calls},
            {"config", "fetch", "rev-parse", "ls-tree", "grep", "log"})

    def test_existing_root_is_probed_in_place(self):
        probe = self.probe(self.register())
        self.assertEqual(probe.authority(str(self.root)), self.SHA)
        self.assertEqual({tuple(argv[:4]) for argv in self.calls}, {
            ("git", "-C", str(self.root), "fetch"),
            ("git", "-C", str(self.root), "rev-parse")})

    def test_prefers_a_linked_github_row(self):
        stale = self.root / "stale"
        stale.mkdir()
        registry = SimpleNamespace(list=lambda: [
            {"slug": "btmerr/agent-os-v1", "root": str(stale),
             "source": "graph", "status": "available"},
            {"slug": "btmerr/agent-os-v1", "root": MAC_ROOT,
             "source": "github", "status": "linked"},
            {"slug": "btmerr/agent-os-v1", "root": str(self.checkout),
             "source": "github", "status": "linked"},
        ])
        self.assertEqual(self.probe(registry).authority(MAC_ROOT), self.SHA)
        self.assert_only_checkout_reads()

    def test_unresolvable_missing_roots_name_the_slug_or_root(self):
        cases = [
            (MAC_ROOT, lambda: self.probe(self.register("btmerr/other")),
             "btmerr/agent-os-v1"),
            ("/gone-root", lambda: self.probe(self.register()), "/gone-root"),
        ]
        for root, make, named in cases:
            with self.subTest(root=root):
                probe = make()
                with self.assertRaises(queue_groom.ProbeUnavailable) as caught:
                    probe.authority(root)
                self.assertIn(named, str(caught.exception))
                with self.assertRaises(queue_groom.ProbeUnavailable):
                    probe.path_exists(root, self.SHA, "agentos/x.py")
        self.assertEqual(self.calls, [])

    def test_origin_naming_another_repository_defers(self):
        self.origin = "https://github.com/someone/else.git"
        probe = self.probe(self.register())
        with self.assertRaises(queue_groom.ProbeUnavailable) as caught:
            probe.authority(MAC_ROOT)
        self.assertIn("btmerr/agent-os-v1", str(caught.exception))
        self.assertIn("someone/else", str(caught.exception))
        self.assertEqual([argv[3] for argv in self.calls], ["config"])
        self.assert_only_checkout_reads()

    def test_default_registry_opens_lazily_from_the_state_root(self):
        self.register()
        with mock.patch.object(queue_groom.subprocess, "run", self.runner):
            probe = queue_groom.OriginMainProbe()
        probe.authority(str(self.root))
        self.assertIsNone(probe._registry)
        self.assertEqual(probe.authority(MAC_ROOT), self.SHA)
        self.assertIsNotNone(probe._registry)
        self.assertEqual(self.calls[2][:3], ["git", "-C", str(self.checkout)])

    def test_injected_runner_reads_the_state_root_registry(self):
        """A runner-only probe still resolves missing roots through the
        registry under AGENTOS_STATE_ROOT, never via git on the root."""
        self.assertEqual(os.environ["AGENTOS_STATE_ROOT"], str(self.root))
        self.register()
        probe = queue_groom.OriginMainProbe(runner=self.runner)
        self.assertEqual(probe.authority(MAC_ROOT), self.SHA)
        self.assertTrue(probe.path_delivered(
            MAC_ROOT, self.SHA, "agentos/queue_groom.py",
            "2026-08-25T21:16:23.318Z"))
        self.assert_only_checkout_reads()
        self.calls.clear()
        self.register("btmerr/other")
        idea = self.sweep(None)
        reason = self.groom_receipts()[0]["deferred"][0]["reason"]
        self.assertEqual(self.groom_receipts()[0]["deferred"][0]["idea_id"],
                         idea.id)
        self.assertIn("origin/main observation unavailable", reason)
        self.assertIn("btmerr/agent-os-v1", reason)
        self.assertFalse([argv for argv in self.calls if MAC_ROOT in argv])

    def sweep(self, registry):
        idea = self.idea("Primary deliverable: agentos/queue_groom.py",
                         repository_root=MAC_ROOT)
        self.service._queue_groom_probe = lambda: self.probe(registry)
        self.service._run_queue_auto_groom()
        head = self.head(idea.id)
        self.assertEqual(head.id, idea.id)
        self.assertEqual(head.payload["repository_root"], MAC_ROOT)
        return idea

    def test_sweep_defers_path_only_evidence_from_the_registered_checkout(self):
        idea = self.sweep(self.register())
        suggestions = [node for node in self.graph.nodes_of_type(
            "Decision", limit=1000)
            if node.payload.get("kind") == "queue_groom_retirement"]
        self.assertEqual(suggestions, [])
        deferred = self.groom_receipts()[0]["deferred"]
        self.assertEqual(deferred[0]["idea_id"], idea.id)
        self.assertIn("missing idea-bound evidence", deferred[0]["reason"])
        self.assertEqual(deferred[0]["evidence"], [
            {"kind": "path", "path": "agentos/queue_groom.py"}])
        self.assertEqual(self.head(idea.id).payload["status"], "queued")
        self.assert_only_checkout_reads()

    def test_sweep_defers_when_no_checkout_is_registered(self):
        idea = self.sweep(self.register("btmerr/other"))
        deferred = self.groom_receipts()[0]["deferred"]
        self.assertEqual([item["idea_id"] for item in deferred], [idea.id])
        self.assertIn("origin/main observation unavailable",
                      deferred[0]["reason"])
        self.assertIn("btmerr/agent-os-v1", deferred[0]["reason"])
        self.assertEqual(self.calls, [])


class OperatorDeliversTest(unittest.TestCase):
    """land --delivers retires the declared idea only after a green landing."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name).resolve()
        self.state_root = self.base / "state"
        self.state_root.mkdir()
        environment = mock.patch.dict(
            os.environ, {"AGENTOS_STATE_ROOT": str(self.state_root)})
        environment.start()
        self.addCleanup(environment.stop)
        os.environ.pop("AGENTOS_BASE_URL", None)
        spec = importlib.util.spec_from_file_location(
            "queue_groom_operator", ROOT / "tools/operator.py")
        self.tool = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.tool)
        # The fail-fast pre-landing pass is proved in test_operator_tool;
        # these tests exercise --delivers after the landing gate.
        self.tool.run_prelanding = lambda worktree, base: 0

    def git(self, cwd: Path, *args: str):
        return subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@t",
             "-c", "commit.gpgsign=false", *args],
            cwd=cwd, check=True, capture_output=True, text=True)

    def make_clone(self) -> Path:
        origin = self.base / "origin.git"
        self.git(self.base, "init", "-q", "-b", "main", "--bare",
                 "origin.git")
        seed = self.base / "seed"
        (seed / "tools").mkdir(parents=True)
        (seed / "tests").mkdir()
        (seed / "tools" / "slopcheck_baselines.json").write_text(
            json.dumps({"hotspots": {}, "near_clone_lines": 0}))
        (seed / "tests" / "test_structure_ratchet.py").write_text(
            "import json\n"
            "from pathlib import Path\n"
            "ROOT = Path(__file__).resolve().parents[1]\n"
            "BASELINES_PATH = ROOT / 'tools' / 'slopcheck_baselines.json'\n"
            "HOTSPOTS = ()\n"
            "HOTSPOT_MEASURES = ('loc',)\n"
            "def load_baselines(path=BASELINES_PATH):\n"
            "    return json.loads(path.read_text())\n"
            "def measure_hotspot(path, root=ROOT):\n"
            "    return {'loc': 0}\n"
            "def measure_near_clone_lines(root=ROOT):\n"
            "    return 0\n")
        (seed / "work.txt").write_text("v1\n")
        self.git(seed, "init", "-q", "-b", "main")
        self.git(seed, "add", "-A")
        self.git(seed, "commit", "-q", "-m", "seed")
        self.git(seed, "remote", "add", "origin", str(origin))
        self.git(seed, "push", "-q", "origin", "main")
        clone = self.base / "clone"
        self.git(self.base, "clone", "-q", str(origin), "clone")
        (clone / "work.txt").write_text("v2\n")
        self.git(clone, "add", "-A")
        self.git(clone, "commit", "-q", "-m", "work")
        return clone

    def advance_origin(self, subject="work"):
        """Push one composed commit to the bare origin, as landclean would.

        Cherry-pick semantics: a new commit identity, the same subject.
        """
        side = self.base / f"composer{len(list(self.base.iterdir()))}"
        self.git(self.base, "clone", "-q",
                 str(self.base / "origin.git"), side.name)
        (side / "work.txt").write_text(f"v2 ({side.name})\n")
        self.git(side, "add", "-A")
        self.git(side, "commit", "-q", "-m", subject)
        self.git(side, "push", "-q", "origin", "main")

    def run_land(self, clone, *, landclean_rc, retire_result=None,
                 delivers="01IDEA", advance_origin=False):
        retired = []

        def fake_retire(arguments):
            retired.append(arguments)
            return retire_result

        def fake_landclean(*_args, **_kwargs):
            if advance_origin:
                self.advance_origin()
            return landclean_rc

        output = io.StringIO()
        with mock.patch.object(self.tool, "run_landclean",
                               side_effect=fake_landclean), \
                mock.patch.object(self.tool, "run_retire_idea",
                                  fake_retire), \
                redirect_stdout(output):
            code = self.tool.land(str(clone), delivers=delivers)
        return code, output.getvalue(), retired

    def test_delivers_cites_only_post_push_observed_commits(self):
        """The retirement reason cites what origin/main actually gained —
        composition can rewrite commit identities, so the pre-composition
        worktree SHAs are never cited (reviewer blocker, round 6)."""
        clone = self.make_clone()
        worktree_sha = self.git(clone, "rev-parse", "HEAD").stdout.strip()
        ok = subprocess.CompletedProcess([], 0, '{"ok": true}', "")
        origin = self.base / "origin.git"

        def landclean_pushes_rewritten_identity(*_args, **_kwargs):
            side = self.base / "composer"
            self.git(self.base, "clone", "-q", str(origin), "composer")
            (side / "work.txt").write_text("v2 (composed)\n")
            self.git(side, "add", "-A")
            self.git(side, "commit", "-q", "-m", "work")
            self.git(side, "push", "-q", "origin", "main")
            return 0

        retired = []

        def fake_retire(arguments):
            retired.append(arguments)
            return ok

        output = io.StringIO()
        with mock.patch.object(
                self.tool, "run_landclean",
                side_effect=landclean_pushes_rewritten_identity), \
                mock.patch.object(self.tool, "run_retire_idea",
                                  fake_retire), \
                redirect_stdout(output):
            code = self.tool.land(str(clone), delivers="01IDEA")

        composed_sha = self.git(
            clone, "rev-parse", "origin/main").stdout.strip()
        self.assertEqual(code, 0)
        self.assertEqual(len(retired), 1)
        self.assertEqual(retired[0]["idea_id"], "01IDEA")
        self.assertIn(composed_sha, retired[0]["reason"])
        self.assertNotIn(worktree_sha, retired[0]["reason"])
        self.assertIn("observed on origin/main", retired[0]["reason"])
        self.assertIn("retired idea 01IDEA", output.getvalue())

    def test_foreign_gate_window_commits_are_never_cited(self):
        """A concurrent automerge landing during the gate window must not
        be attributed to this idea (fresh-review defect, direct landing)."""
        clone = self.make_clone()
        ok = subprocess.CompletedProcess([], 0, '{"ok": true}', "")

        def landclean_with_foreign_traffic(*_args, **_kwargs):
            self.advance_origin(subject="unrelated: concurrent automerge")
            self.advance_origin(subject="work")
            return 0

        retired = []

        def fake_retire(arguments):
            retired.append(arguments)
            return ok

        output = io.StringIO()
        with mock.patch.object(self.tool, "run_landclean",
                               side_effect=landclean_with_foreign_traffic), \
                mock.patch.object(self.tool, "run_retire_idea",
                                  fake_retire), \
                redirect_stdout(output):
            code = self.tool.land(str(clone), delivers="01IDEA")

        self.assertEqual(code, 0)
        reason = retired[0]["reason"]
        log = self.git(clone, "log", "--format=%H %s", "-2",
                       "origin/main").stdout
        foreign_sha = next(line.split()[0] for line in log.splitlines()
                           if "unrelated" in line)
        ours_sha = next(line.split()[0] for line in log.splitlines()
                        if "unrelated" not in line)
        self.assertNotIn(foreign_sha, reason)
        self.assertIn(ours_sha, reason)

    def test_delivers_without_observed_commits_never_retires(self):
        """No citable post-push evidence -> recoverable failure, never an
        evidence-free retirement (reviewer blocker, round 7)."""
        clone = self.make_clone()
        ok = subprocess.CompletedProcess([], 0, '{"ok": true}', "")

        code, out, retired = self.run_land(
            clone, landclean_rc=0, retire_result=ok)

        self.assertEqual(code, 1)
        self.assertEqual(retired, [])
        self.assertIn("NOT retiring idea 01IDEA", out)
        self.assertIn("retire manually", out)

    def test_failed_landing_never_retires(self):
        clone = self.make_clone()
        retire = mock.Mock()

        output = io.StringIO()
        with mock.patch.object(self.tool, "run_landclean",
                               return_value=3), \
                mock.patch.object(self.tool, "run_retire_idea", retire), \
                redirect_stdout(output):
            code = self.tool.land(str(clone), delivers="01IDEA")

        self.assertEqual(code, 3)
        retire.assert_not_called()

    def test_failed_post_landing_retirement_is_a_real_failure(self):
        clone = self.make_clone()
        failed = subprocess.CompletedProcess(
            [], 1, "", "tool error: idea.not_found")

        code, out, retired = self.run_land(
            clone, landclean_rc=0, retire_result=failed,
            advance_origin=True)

        self.assertEqual(code, 1)
        self.assertEqual(len(retired), 1)
        self.assertIn("retiring idea 01IDEA FAILED", out)
        self.assertIn("idea.not_found", out)
        self.assertIn("retry with:", out)

    def test_failed_post_landing_retirement_names_handover_primary(self):
        target = "https://new-primary.example"
        (self.state_root / "writer-handover.json").write_text(
            json.dumps({"to": target}))
        clone = self.make_clone()
        failed = subprocess.CompletedProcess([], 1, "", "unreachable")
        environment = dict(os.environ)

        code, out, retired = self.run_land(
            clone, landclean_rc=0, retire_result=failed, advance_origin=True)

        self.assertEqual(code, 1)
        landed = self.git(clone, "rev-parse", "origin/main").stdout.strip()
        self.assertEqual(retired, [{
            "idea_id": "01IDEA", "actor": "operator",
            "reason": "landed via operator land --delivers; commits observed "
                      "on origin/main after the push: " + landed,
        }])
        self.assertIn(f"writer handover target: {target}\n", out)
        self.assertIn(f"retry with: AGENTOS_BASE_URL={target} "
                      "python3 tools/mcpcall.py retire_idea ", out)
        self.assertEqual(dict(os.environ), environment)

    def assert_retirement_retry(self, prefix="", target=None):
        failed = subprocess.CompletedProcess([], 1, "", "unreachable")
        output = io.StringIO()
        environment = dict(os.environ)
        with mock.patch.object(self.tool, "run_retire_idea",
                               return_value=failed) as retire, redirect_stdout(output):
            code = self.tool._retire_delivered_idea("01IDEA", ["landed-sha"])
        arguments = {
            "idea_id": "01IDEA", "actor": "operator",
            "reason": "landed via operator land --delivers; commits observed "
                      "on origin/main after the push: landed-sha",
        }
        self.assertEqual(code, 1)
        retire.assert_called_once_with(arguments)
        self.assertEqual(dict(os.environ), environment)
        expected = "landing succeeded but retiring idea 01IDEA FAILED: unreachable\n"
        if target is not None:
            expected += f"writer handover target: {target}\n"
        expected += ("retry with: " + prefix
                     + "python3 tools/mcpcall.py retire_idea "
                     + json.dumps({"idea_id": arguments["idea_id"],
                                   "reason": arguments["reason"],
                                   "actor": arguments["actor"]}) + "\n")
        self.assertEqual(output.getvalue(), expected)

    def test_handover_retry_quotes_target_and_accepts_300_characters(self):
        for target in ("https://primary.example/a?x='value'&y=$(whoami);z=`id`",
                       "https://" + "x" * 292):
            with self.subTest(target=target):
                (self.state_root / "writer-handover.json").write_text(
                    json.dumps({"to": target}))
                self.assert_retirement_retry(
                    prefix=f"AGENTOS_BASE_URL={shlex.quote(target)} ", target=target)

    def test_handover_retry_keeps_original_output_for_invalid_markers(self):
        marker = self.state_root / "writer-handover.json"
        self.assert_retirement_retry()  # Missing marker.
        for contents in ("{", "[]", "null", "{}", '{"to": 42}',
                         '{"to": null}', '{"to": []}', '{"to": "http://primary"}',
                         '{"to": "HTTPS://primary"}', '{"to": ""}',
                         json.dumps({"to": "https://" + "x" * 293})):
            with self.subTest(contents=contents):
                marker.write_text(contents)
                self.assert_retirement_retry()
        marker.write_bytes(b"\xff")
        self.assert_retirement_retry()
        with mock.patch.object(Path, "read_text", side_effect=PermissionError):
            self.assert_retirement_retry()

    def test_handover_retry_respects_existing_base_url(self):
        (self.state_root / "writer-handover.json").write_text(
            json.dumps({"to": "https://new-primary.example"}))
        for configured in ("https://configured.example", ""):
            with self.subTest(configured=configured), mock.patch.dict(
                    os.environ, {"AGENTOS_BASE_URL": configured}), mock.patch.object(
                    Path, "read_text", side_effect=AssertionError("marker read")):
                self.assert_retirement_retry()

    def test_already_retired_idea_is_an_idempotent_success(self):
        clone = self.make_clone()
        already = subprocess.CompletedProcess(
            [], 1, "", "tool error: idea.already_retired")

        code, out, retired = self.run_land(
            clone, landclean_rc=0, retire_result=already,
            advance_origin=True)

        self.assertEqual(code, 0)
        self.assertIn("already retired", out)

    def test_main_routes_delivers_flag(self):
        clone = self.make_clone()
        seen = {}

        def fake_land(worktree, expect=None, delivers=None, skip_prelanding=False,
                      serial=False, queue=False, **_landing_options):
            seen["delivers"] = delivers
            return 0

        with mock.patch.object(self.tool, "land", fake_land):
            code = self.tool.main(
                ["land", str(clone), "--delivers", "01IDEA"])
        self.assertEqual(code, 0)
        self.assertEqual(seen["delivers"], "01IDEA")


if __name__ == "__main__":
    unittest.main()


class GroomEvidenceTest(NativeGraphCase):
    """Evidence-based retirement: verified citations retire, everything else stamps."""

    class _Idea:
        def __init__(self, ident, created_at, status="queued", text="Add a thing"):
            self.id, self.created_at, self.type = ident, created_at, "Idea"
            self.payload = {"status": status, "text": text}

    class _Transport:
        engine_id = "codex"

        def __init__(self, message):
            self.message, self.calls = message, []

        def run_turn(self, **kwargs):
            self.calls.append(kwargs)
            return SimpleNamespace(message=self.message)

    def setUp(self):
        from agentos import groom_evidence
        super().setUp()
        self.module = groom_evidence

    def _idea(self, text="Add a thing", age_days=3):
        created = time.time() - age_days * 86400
        node = self.graph.put_node("Idea", {"status": "queued", "text": text,
                                            "repository_root": self.root.as_posix()}, {"creator": "test"})
        return node, created

    def test_candidates_skip_young_ideas_and_fresh_stamps(self):
        now = time.time()
        for ident in ("old", "young", "done"):  # Stamps are read from the graph.
            self.graph.put_node("Idea", {"status": "queued", "text": ident},
                                {"creator": "test"}, node_id=ident)
        old = self._Idea("old", "2026-01-01T00:00:00Z")
        young = self._Idea("young", time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)))
        retired = self._Idea("done", "2026-01-02T00:00:00Z", status="retired")
        chosen = self.module.candidates(self.graph, [young, retired, old], now=now, budget=5)
        self.assertEqual([idea.id for idea in chosen], ["old"])
        stamped, _ = self._idea("Stamped")
        self.module.record(self.graph, stamped, {"delivered": False, "reason": "no", "citations": []},
                           [], retired=False, head=None, now=now - 3600)
        self.assertEqual(self.module.candidates(self.graph, [stamped], now=now), [])
        self.assertEqual(
            [idea.id for idea in self.module.candidates(
                self.graph, [stamped], now=now + self.module.REASSESS_AFTER_SECONDS + 1)],
            [stamped.id])
        # Delivered but not retired (unverified citation or refused seam):
        # retry on the next sweep instead of waiting out the week.
        blocked, _ = self._idea("Blocked")
        later = now + 2 * 86400  # past the minimum idea age, stamp still fresh
        self.module.record(self.graph, blocked, {"delivered": True, "reason": "yes", "citations": [
            {"kind": "pull_request", "value": "1"}]}, [], retired=False, head=None, now=later - 60)
        self.assertEqual([idea.id for idea in self.module.candidates(self.graph, [blocked], now=later)], [blocked.id])

    def test_assess_parses_schema_reply_and_treats_garbage_as_negative(self):
        idea, _ = self._idea()
        transport = self._Transport(json.dumps({"delivered": True, "reason": "PR landed",
            "citations": [{"kind": "pull_request", "value": "#123"}, {"kind": "bogus", "value": "x"}]}))
        verdict = self.module.assess(transport, self.root, idea)
        self.assertTrue(verdict["delivered"])
        self.assertEqual(verdict["citations"], [{"kind": "pull_request", "value": "#123"}])
        self.assertEqual(transport.calls[0]["reasoning_effort"], "low")
        self.assertIn("Add a thing", transport.calls[0]["prompt"])
        self.assertFalse(self.module.assess(self._Transport("not json"), self.root, idea)["delivered"])

    def test_verify_citations_confirms_merged_prs_and_present_symbols_only(self):
        (self.root / "pkg").mkdir()
        (self.root / "pkg" / "mod.py").write_text("def deliver_outcome():\n    return 1\n")

        def fake_git(argv, **_kwargs):
            # Squash subjects end with "(#N)"; #999 only appears mid-subject.
            subjects = {"#123": "agentos: deliver the outcome (#123)\n",
                        "#999": "mention of #999 in passing\n"}
            return SimpleNamespace(returncode=0, stdout=subjects.get(argv[argv.index("--grep") + 1], ""))

        verified = self.module.verify_citations(self.root, [
            {"kind": "pull_request", "value": "#123"}, {"kind": "pull_request", "value": "999"},
            {"kind": "path", "value": "pkg/mod.py::deliver_outcome"},
            {"kind": "path", "value": "pkg/mod.py::missing_symbol"},
            {"kind": "path", "value": "../outside.py"},
            {"kind": "path", "value": "pkg/nope.py"},
        ], run=fake_git)
        self.assertEqual(verified, [{"kind": "pull_request", "value": "123"},
                                    {"kind": "path", "value": "pkg/mod.py::deliver_outcome"}])

    def test_run_assessments_retires_only_on_verified_evidence_and_stamps_both(self):
        delivered, _ = self._idea("Delivered thing")
        open_idea, _ = self._idea("Still open thing")
        replies = {delivered.id: json.dumps({"delivered": True, "reason": "landed",
                                             "citations": [{"kind": "pull_request", "value": "77"}]}),
                   open_idea.id: json.dumps({"delivered": True, "reason": "claims", "citations": [
                       {"kind": "pull_request", "value": "5"}]})}

        class Routed:
            engine_id = "codex"

            def run_turn(inner, **kwargs):
                text = kwargs["prompt"]
                return SimpleNamespace(message=replies[delivered.id] if "Delivered thing" in text
                                       else replies[open_idea.id])

        retired = []
        outcomes = self.module.run_assessments(
            self.graph, [delivered, open_idea], transport=Routed(),
            repo_root_for=lambda idea: self.root,
            retire=lambda idea_id, reason, verified: retired.append((idea_id, reason)) or True,
            verify=lambda root, citations: [c for c in citations if c["value"] == "77"],
            head_for=lambda root: "abc123")
        self.assertEqual([(o["idea_id"], o["retired"]) for o in outcomes],
                         [(delivered.id, True), (open_idea.id, False)])
        self.assertEqual(retired[0][0], delivered.id)
        self.assertIn("PR #77", retired[0][1])
        stamp = self.module.latest_stamp(self.graph, open_idea.id)
        self.assertFalse(stamp.payload["retired"])
        self.assertEqual(stamp.payload["verified_citations"], [])
        self.assertEqual(self.module.latest_stamp(self.graph, delivered.id).payload["repository_head"], "abc123")
