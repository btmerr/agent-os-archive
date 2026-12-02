import json
import unittest
from unittest import mock

from psycopg.errors import InsufficientPrivilege

from agentos.graph import GraphError
from agentos.replay import replay_mission
from tests.factories import NativeGraphCase
from tests.native_case import refuse_sqlite_graph


def setUpModule():
    # A converted module never falls back to the SQLite graph.
    unittest.addModuleCleanup(refuse_sqlite_graph())


class NativeTamper:
    def _tamper(self, sql: str, params: tuple = ()) -> None:
        # The superuser connection bypasses the runtime role's write path.
        with self.admin.transaction():
            self.admin.execute(sql, params)


class ReplayTests(NativeTamper, NativeGraphCase):
    def setUp(self):
        super().setUp()
        # Replay finds retained run artifacts under the state root's runs/.
        self.graph.state_root = self.root

    def _seed(self):
        g = self.graph
        idea = g.put_node("Idea", {"text": "replay"}, {"creator": "brian"})
        conversation = g.put_node("Conversation", {"turns": []},
                                  {"creator": "oracle"})
        g.put_edge(conversation.id, idea.id, "derived_from")
        mission = g.put_node("Mission", {"goal": "reconstruct", "digest": "spec"},
                             {"creator": "oracle", "conversation": conversation.id})
        g.put_edge(conversation.id, mission.id, "proposes")
        decision = g.put_node("Decision", {"options": ["approve"],
            "mission_digest": mission.digest}, {"creator": "agentos"})
        g.put_edge(decision.id, mission.id, "decides")
        answer = g.put_node("Answer", {"choice": "approve"}, {"creator": "brian"})
        g.put_edge(answer.id, decision.id, "answers")
        run_dir = self.root / "runs" / "recorded"
        run_dir.mkdir(parents=True)
        (run_dir / "stdout").write_text("retained output", encoding="utf-8")
        allocation = {"run_id": "recorded", "repository_root": "/repo",
                      "base_commit": "abc", "branch_name": "agentos/run",
                      "worktree_path": "/worktree", "created_at": "then",
                      "status": "active"}
        run = g.put_node("Run", {"engine": "codex", "allocation": allocation,
            "run_dir": run_dir.as_posix()}, {"creator": "agentos"})
        g.put_edge(mission.id, run.id, "executed_as")
        for node_type, payload, edge in (
            ("Event", {"kind": "run.finished"}, "produced"),
            ("Evidence", {"passed": True}, "produced"),
            ("Review", {"approve": True}, "reviewed_by"),
            ("PullRequest", {"number": 1}, "delivered_as"),
        ):
            node = g.put_node(node_type, payload, {"creator": "agentos"})
            g.put_edge(run.id, node.id, edge)
            if node_type == "PullRequest":
                pr = node
        receipt = g.put_node("Receipt", {"run": run.id, "effect": "merge"},
                             {"creator": "agentos"})
        g.put_edge(receipt.id, pr.id, "receipt_of")
        return mission

    def test_complete_deterministic_replay(self):
        mission = self._seed()
        first = replay_mission(self.graph, mission.id, mission_state="SETTLED")
        second = replay_mission(self.graph, mission.id, mission_state="SETTLED")
        self.assertEqual(first, second)
        self.assertEqual([entry["type"] for entry in first["timeline"]],
            ["Idea", "Conversation", "Mission", "Decision", "Answer", "Run",
             "Event", "Evidence", "Review", "PullRequest", "Receipt"])
        context = first["runs"][0]["execution_context"]
        self.assertEqual(context["repository_root"], "/repo")
        self.assertEqual(context["base_commit"], "abc")
        self.assertEqual(context["branch_name"], "agentos/run")
        self.assertEqual(context["worktree_path"], "/worktree")
        self.assertEqual(first["runs"][0]["retained_artifacts"][0]["size"], 15)

    def test_tamper_is_visible_and_changes_digest(self):
        mission = self._seed()
        before = replay_mission(self.graph, mission.id)
        self._tamper("UPDATE agentos.graph_nodes SET payload = %s WHERE workspace_id = %s AND id = %s",
                     (json.dumps({"goal": "tampered"}).encode(), self.scope.workspace, mission.id))
        after = replay_mission(self.graph, mission.id)
        item = next(x for x in after["timeline"] if x["id"] == mission.id)
        self.assertFalse(item["integrity"]["content_digest_matches"])
        self.assertFalse(after["integrity"]["graph_chain"]["healthy"])
        self.assertNotEqual(before["replay_digest"], after["replay_digest"])

    def test_unknown_mission_is_structured(self):
        with self.assertRaises(GraphError) as raised:
            replay_mission(self.graph, "missing")
        self.assertEqual(raised.exception.code, "graph.node_not_found")

    def test_readonly_replay_is_byte_for_byte_pure(self):
        mission = self._seed()
        before = self._snapshot()
        token = self.graph.mutation_token()
        # The reader-only principal stands in for the read-only SQLite open.
        readonly = self.reader_graph()
        readonly.state_root = self.root
        replay_mission(readonly, mission.id)
        with self.assertRaisesRegex(InsufficientPrivilege, "storage.project_forbidden"):
            readonly.put_node("Event", {"kind": "replay.write"}, {"creator": "test"})
        self.assertEqual(token, self.graph.mutation_token())
        self.assertEqual(before, self._snapshot())

    def _snapshot(self):
        return [(p.relative_to(self.root).as_posix(), p.stat().st_size,
                 p.stat().st_mtime_ns) for p in sorted(self.root.rglob("*"))]


class ReplayChainIntegrityTests(NativeTamper, NativeGraphCase):
    """replay["integrity"]["graph_chain"] must certify all three
    verify_integrity() dimensions, not the payload chain alone."""

    def _seed(self):
        g = self.graph
        idea = g.put_node("Idea", {"text": "replay"}, {"creator": "brian"})
        mission = g.put_node(
            "Mission", {"goal": "reconstruct", "digest": "spec"},
            {"creator": "oracle"})
        g.put_edge(idea.id, mission.id, "proposes")
        return mission

    def test_healthy_graph_reports_healthy_chain(self):
        mission = self._seed()
        replay = replay_mission(self.graph, mission.id)
        chain = replay["integrity"]["graph_chain"]
        self.assertTrue(chain["healthy"])
        self.assertIsNone(chain["first_break"])

    def test_envelope_only_corruption_is_reported_unhealthy(self):
        mission = self._seed()
        extra = self.graph.put_node("Idea", {"n": 1}, {"creator": "test"})
        self._tamper("UPDATE agentos.graph_nodes SET type='Mission' WHERE workspace_id=%s AND id=%s",
                     (self.scope.workspace, extra.id))
        report = self.graph.verify_integrity()
        self.assertTrue(report["payload_chain"]["healthy"])
        self.assertFalse(report["envelope_chain"]["healthy"])
        replay = replay_mission(self.graph, mission.id)
        chain = replay["integrity"]["graph_chain"]
        self.assertFalse(chain["healthy"])
        # The native report names a failed workspace, not the dimension;
        # the dimension is asserted on the report above.
        self.assertEqual(chain["first_break"], "workspace_integrity_failed")

    def test_asserted_edge_only_corruption_is_reported_unhealthy(self):
        mission = self._seed()
        a = self.graph.put_node("Idea", {"n": 1}, {"creator": "test"})
        b = self.graph.put_node("Mission", {"n": 2}, {"creator": "test"})
        edge = self.graph.put_edge(a.id, b.id, "proposes", kind="asserted")
        # Reverse the asserted edge in place; its commitment no longer matches.
        self._tamper(
            "UPDATE agentos.graph_edges SET src=%s, dst=%s WHERE workspace_id=%s AND id=%s",
            (b.id, a.id, self.scope.workspace, edge.id),
        )
        report = self.graph.verify_integrity()
        self.assertTrue(report["payload_chain"]["healthy"])
        self.assertFalse(report["edge_chain"]["healthy"])
        replay = replay_mission(self.graph, mission.id)
        chain = replay["integrity"]["graph_chain"]
        self.assertFalse(chain["healthy"])
        self.assertEqual(chain["first_break"], "workspace_integrity_failed")

    def test_replay_calls_verify_integrity_exactly_once(self):
        mission = self._seed()
        with mock.patch.object(
                self.graph, "verify_integrity",
                wraps=self.graph.verify_integrity) as verify:
            replay_mission(self.graph, mission.id)
        self.assertEqual(verify.call_count, 1)


if __name__ == "__main__":
    unittest.main()
