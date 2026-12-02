"""Conversation binding history shares the Mission adoption transaction."""

import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

from agentos import conversation_history as history
from agentos.graph import GraphError
from agentos.service import MissionService
from agentos.storage.blobs import BlobStore
from agentos.storage.conversation_import import _binding
from agentos.storage.database import StorageError
from agentos.storage.conversations import ConversationStore, comparison
from agentos.storage.journal import append, envelopes
from agentos.storage.service import PostgresServicePersistence
from tests.native_case import NativeCase, refuse_sqlite_graph


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


class ConversationHistoryTests(NativeCase):
    def test_import_requires_exact_root_proposal_and_scoped_causal_evidence(self):
        source = sqlite3.connect(":memory:")
        self.addCleanup(source.close)
        source.row_factory = sqlite3.Row
        source.executescript("""
            CREATE TABLE nodes(id TEXT PRIMARY KEY, type TEXT);
            CREATE TABLE edges(id INTEGER PRIMARY KEY, src TEXT, dst TEXT, type TEXT, kind TEXT);
            INSERT INTO nodes VALUES('root','Conversation'),('mission','Mission');
            INSERT INTO edges(src,dst,type,kind) VALUES('root','mission','proposes','asserted');
        """)
        project = uuid4()
        row = {"conversation_root": "root", "mission_id": "mission", "updated_at": "2024-01-01T00:00:00Z"}
        def manifest():
            return {"node_projects": {n["id"]: str(project) for n in source.execute("SELECT id FROM nodes")},
                    "edge_projects": {str(e["id"]): str(project) for e in source.execute("SELECT id FROM edges")}}
        self.assertIsNone(_binding(source, row, None, project, manifest()))
        source.execute("INSERT INTO nodes VALUES('unrelated','Mission')")
        with self.assertRaisesRegex(StorageError, "proposal_missing"):
            _binding(source, {**row, "mission_id": "unrelated"}, None, project, manifest())
        source.execute("INSERT INTO nodes VALUES('revision','Conversation')")
        source.execute("INSERT INTO edges(src,dst,type,kind) VALUES('revision','root','supersedes','asserted')")
        with self.assertRaisesRegex(StorageError, "root_mismatch"):
            _binding(source, {**row, "conversation_root": "revision"}, None, project, manifest())
        source.execute("INSERT INTO nodes VALUES('event','Event')")
        recorded = {"id": "event", "payload": {"kind": "conversation.bound", "revision_id": "root"}}
        with self.assertRaisesRegex(StorageError, "causal_link_missing"):
            _binding(source, row, recorded, project, manifest())
        edge_id = source.execute("INSERT INTO edges(src,dst,type,kind) VALUES('root','event','produced','asserted')").lastrowid
        wrong = manifest()
        wrong["edge_projects"][str(edge_id)] = str(uuid4())
        with self.assertRaisesRegex(StorageError, "causal_link_missing"):
            _binding(source, row, recorded, project, wrong)
        self.assertEqual("root", _binding(source, row, recorded, project, manifest()))

    def setUp(self):
        super().setUp()
        directory = self.enterContext(tempfile.TemporaryDirectory(dir=os.environ.get("AGENTOS_STATE_ROOT")))
        self.root = Path(directory)
        blobs = BlobStore(self.root / "blobs")
        self.graph.blobs = blobs
        host = self.identities.host(self.scope.workspace, "conversation history fixture")
        self.service = MissionService(self.graph, state_root=self.root / "state",
            oracle_transports={}, engines={},
            persistence=PostgresServicePersistence(self.graph, host=host, notification_channels=[], blobs=blobs))
        self.addCleanup(self.service.notifier.close)
        self.conversation = self.graph.put_node("Conversation", {"turns": []}, {"creator": "fixture"})
        self.mission = self.graph.put_node("Mission", {"goal": "fixture"}, {"creator": "fixture"})
        self.graph.put_edge(self.conversation.id, self.mission.id, "proposes")
        self.conversations = ConversationStore(self.database)

    def comparison(self):
        with self.admin.transaction():
            return comparison(self.admin, self.scope.workspace)

    def node_count(self):
        return self.admin.execute("SELECT count(*) FROM agentos.graph_nodes WHERE workspace_id=%s AND project_id=%s",
                                  (self.scope.workspace, self.project)).fetchone()[0]

    def test_service_commits_binding_history_and_mission_together(self):
        self.service._absorb_planner_view({"conversation_id": self.conversation.id, "mission_id": self.mission.id})
        self.assertTrue(self.comparison()["equal"])
        self.assertEqual(self.mission.id, self.conversations.get(self.scope, self.project, self.conversation.id)["mission_id"])
        self.assertEqual("SPEC_READY", self.graph.mission_rows(mission_id=self.mission.id)[0]["state"])
        self.assertTrue(self.graph.verify_integrity()["healthy"])

    def test_failed_adoption_rolls_back_binding_and_graph_facts(self):
        count = self.node_count()
        with patch("agentos.storage.workflow.WorkflowStore.adopt_recorded", side_effect=RuntimeError("injected")):
            with self.assertRaises(RuntimeError):
                self.service._absorb_planner_view({"conversation_id": self.conversation.id, "mission_id": self.mission.id})
        self.assertIsNone(self.conversations.get(self.scope, self.project, self.conversation.id))
        self.assertEqual([], self.graph.mission_rows(limit=100))
        self.assertEqual(count, self.node_count())

    def test_exact_root_beyond_old_256_revision_limit(self):
        current = self.conversation
        with self.graph.transaction() as tx:
            for number in range(300):
                successor = tx.put_node("Conversation", {"turn": number}, {"creator": "fixture"})
                tx.put_edge(successor.id, current.id, "supersedes")
                current = successor
        self.assertEqual(self.conversation.id, self.service._conversation_root(current.id))
        self.service._absorb_planner_view({"conversation_id": current.id})
        self.assertTrue(self.comparison()["equal"])

    def test_wrong_proposal_or_ambiguous_root_refuses_without_binding(self):
        unrelated = self.graph.put_node("Conversation", {}, {"creator": "fixture"})
        with self.assertRaisesRegex(StorageError, "conversation_proposal_binding_missing"):
            self.service._absorb_planner_view({"conversation_id": unrelated.id, "mission_id": self.mission.id})
        newer = self.graph.put_node("Conversation", {}, {"creator": "fixture"})
        self.graph.put_edge(newer.id, self.conversation.id, "supersedes")
        self.graph.put_edge(newer.id, unrelated.id, "supersedes")
        with self.assertRaisesRegex(StorageError, "conversation_lineage_invalid"):
            self.service._conversation_root(newer.id)
        with self.assertRaisesRegex(StorageError, "conversation_lineage_invalid"):
            self.service._absorb_planner_view({"conversation_id": newer.id, "mission_id": self.mission.id})
        self.assertIsNone(self.conversations.get(self.scope, self.project, unrelated.id))
        self.assertIsNone(self.conversations.get(self.scope, self.project, self.conversation.id))
        self.assertEqual([], self.graph.mission_rows(limit=100))

    def test_baseline_preserves_legacy_binding_without_inventing_revision(self):
        from psycopg.rows import dict_row

        current = {"conversation_root": self.conversation.id, "mission_id": self.mission.id,
                   "updated_at": "2024-01-01T00:00:00+00:00"}
        body = {"schema": "agentos.conversation-history.v1", "kind": "conversation.baseline",
                "prior": None, "current": current, "revision_id": None}
        # Seed the migration fact and revisionless projection as an administrator.
        with self.admin.transaction(), self.admin.cursor(row_factory=dict_row) as conn:
            conn.execute("SET LOCAL search_path TO agentos,pg_catalog")
            conn.execute("SELECT set_config('agentos.workspace_id',%s,true),set_config('agentos.principal_id',%s,true)",
                         (str(self.scope.workspace), str(self.scope.principal)))
            position = append(conn, self.scope, self.project, stream=f"conversation:{self.conversation.id}",
                              version=0, kind="conversation.baseline", payload=body)
            conn.execute("INSERT INTO conversation_bindings VALUES(%s,%s,%s,NULL,%s,%s,0,%s)",
                         (self.scope.workspace, self.project, self.conversation.id, self.mission.id,
                          current["updated_at"], position))
        with self.admin.transaction():
            facts = list(envelopes(self.admin, self.scope.workspace, "conversation.baseline"))
        self.assertEqual(1, len(facts))
        self.assertIsNone(facts[0]["payload"]["revision_id"])
        self.assertEqual(current, facts[0]["payload"]["current"])
        self.assertEqual(1, self.comparison()["current_rows"])
        self.assertTrue(self.comparison()["equal"])
        binding = self.conversations.get(self.scope, self.project, self.conversation.id)
        self.assertIsNone(binding["revision_id"])
        self.assertEqual(current["updated_at"], binding["updated_at"])
        with self.admin.transaction():
            self.admin.execute("UPDATE agentos.conversation_bindings SET updated_at=updated_at + interval '1 second' "
                               "WHERE workspace_id=%s AND conversation_root=%s",
                               (self.scope.workspace, self.conversation.id))
        drift = self.comparison()
        self.assertFalse(drift["equal"])
        self.assertEqual([self.conversation.id], drift["mismatched_rows"])

    def test_cycle_and_truncation_are_not_returned_as_roots(self):
        with self.assertRaisesRegex(GraphError, "lineage_cycle"):
            history.find_root("one", lambda _: ["one"])
        with self.assertRaisesRegex(GraphError, "lineage_limit"):
            history.find_root(0, lambda n: [n + 1], limit=3)
