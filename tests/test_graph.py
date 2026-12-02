import copy
import hashlib
import itertools
import json
import os
import pickle
import sqlite3
import tempfile
import threading
import time
import unittest
import uuid
from contextlib import closing, contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from agentos.doctor import diagnose, shallow_diagnose
from agentos.evidence import _chain_from_integrity
from agentos.graph import (
    EDGE_TYPES, Graph, GraphError, NODE_TYPES, _FrozenDict, _FrozenList,
    _AUTHORIZATION_ACTION_SQL, _AUTHORIZATION_DECISION_SQL,
    _AUTHORIZATION_LATEST_ANSWER_SQL, _LATEST_DIAGNOSIS_SQL,
    _TRUST_JUDGMENT_PAIRS_SQL, _DDL, _edge_chain_hash, _edge_commitment,
    _freeze,
)
from agentos.ids import canonical_json, content_digest
from agentos.storage.report_snapshot import export_snapshot
from tests.native_case import NativeCase


PROV = {"creator": "test"}


class SnapshotCase(NativeCase):
    """Nodes are written to a native graph, exported to a SQLite report
    snapshot, and read back through ``Graph.open_readonly``: the only way
    Agent OS reads a SQLite graph now that the writable store is retired."""

    def setUp(self):
        super().setUp()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self._exports = itertools.count()

    def export(self, edit=None):
        """Export the native graph; ``edit`` may change the file before it
        is read (tamper with rows, add filler, or plant legacy rows)."""
        path = Path(self.tmp.name) / f"report-{next(self._exports)}.sqlite3"
        export_snapshot(None, path, graph=self.graph)
        if edit is not None:
            with closing(sqlite3.connect(path)) as conn, conn:
                conn.row_factory = sqlite3.Row
                edit(conn)
        return path

    def snapshot(self, edit=None):
        graph = Graph.open_readonly(self.export(edit))
        self.addCleanup(graph.close)
        return graph


def _bulk_events(ids):
    """An edit that raw-inserts unrelated Event filler after the export."""
    digest = content_digest({"kind": "bulk"})

    def edit(conn):
        conn.executemany(
            "INSERT INTO nodes(id,type,schema_version,payload,provenance,"
            "digest,chain_hash,created_at) VALUES(?,?,?,?,?,?,?,?)",
            ((node_id, "Event", 1, '{"kind":"bulk"}', '{"creator":"test"}',
              digest, None, "2026-01-01T00:00:00Z") for node_id in ids))
    return edit


def _legacy_prefix(conn):
    """Plant a schema-v1 node and asserted edge before every exported row:
    no chain hash and no commitments, so each chain grandfathers one row."""
    conn.execute(
        "INSERT INTO nodes(rowid,id,type,schema_version,payload,provenance,"
        "digest,created_at) VALUES(0,?,?,?,?,?,?,?)",
        ("legacy", "Idea", 1, '{"legacy":true}', '{"creator":"old"}',
         content_digest({"legacy": True}), "2025-01-01T00:00:00.000Z"))
    conn.execute(
        "INSERT INTO edges(id,src,dst,type,kind,created_at) VALUES(0,?,?,?,?,?)",
        ("legacy", "legacy", "proposes", "asserted", "2025-01-01T00:00:00.000Z"))


def _sql(statement, params=()):
    return lambda conn: conn.execute(statement, params)


class GraphTest(SnapshotCase):
    def test_round_trips_every_node_type(self):
        self.assertEqual(len(NODE_TYPES), 12)
        written = []
        for i, node_type in enumerate(sorted(NODE_TYPES)):
            payload = {"n": i, "label": f"a {node_type}"}
            written.append((self.graph.put_node(node_type, payload, PROV), payload))
        snapshot = self.snapshot()
        for node, payload in written:
            loaded = snapshot.get(node.id)
            self.assertEqual(loaded.type, node.type)
            self.assertEqual(loaded.payload, payload)
            self.assertEqual(loaded.provenance["creator"], "test")
            self.assertEqual(loaded.digest, content_digest(payload))
            self.assertTrue(snapshot.verify(node.id))

    def test_latest_run_receipt_filters_before_limit(self):
        self.assertIsNone(self.snapshot().latest_run_receipt("run", effect="merge"))
        self.graph.put_node("Receipt", {"run": "run", "effect": "merge"}, PROV)
        wanted = self.graph.put_node("Receipt", {"run": "run", "effect": "merge"}, PROV)
        self.graph.put_node("Receipt", {"run": "other", "effect": "merge"}, PROV)
        self.graph.put_node("Receipt", {"run": "run", "effect": "notification"}, PROV)
        self.assertEqual(self.snapshot().latest_run_receipt("run", effect="merge").id, wanted.id)

    def test_event_stream_filters_kind_across_small_batches(self):
        wanted = []
        for index in range(7):
            wanted.append(self.graph.put_node("Event", {"kind": "fixture.stream", "index": index}, PROV).id)
            self.graph.put_node("Event", {"kind": "unrelated"}, PROV)
        snapshot = self.snapshot()
        self.assertEqual([node.id for node in snapshot.iter_events(kind="fixture.stream", batch_size=2)], wanted)
        with self.assertRaises(GraphError):
            list(snapshot.iter_events(kind="fixture.stream", batch_size=0))

    def test_event_prefix_filter_applies_payload_filters_before_limit(self):
        wanted = self.graph.put_node("Event", {
            "kind": "operator_brain.action", "brain_epoch": 2,
            "agent_role": "operator",
        }, PROV)
        self.graph.put_node("Event", {
            "kind": "operator_brain.action", "brain_epoch": 2,
            "agent_role": "assistant",
        }, PROV)
        self.graph.put_node("Event", {
            "kind": "operator_brain.action", "brain_epoch": 2,
            "agent_role": "operator",
        }, {"creator": "mallory"})
        self.graph.put_node("Event", {"kind": "workflow.transition"}, PROV)

        selected = self.snapshot().events_with_kind_prefix(
            kind_prefix="operator_brain.",
            payload_equals={"brain_epoch": 2, "agent_role": "operator"},
            creator="test",
            limit=1)

        self.assertEqual([node.id for node in selected], [wanted.id])

    def test_unknown_types_rejected(self):
        # The native graph is the only writer; it refuses at write time.
        with self.assertRaises(GraphError):
            self.graph.put_node("StatusDocument", {}, PROV)
        a = self.graph.put_node("Idea", {"t": "x"}, PROV)
        b = self.graph.put_node("Mission", {"t": "y"}, PROV)
        with self.assertRaises(GraphError):
            self.graph.put_edge(a.id, b.id, "blessed_by")
        with self.assertRaises(GraphError):
            self.graph.put_edge(a.id, b.id, "proposes", kind="inferred")
        with self.assertRaises(GraphError):
            self.graph.put_node("Idea", {"t": "x"}, {"model": "m"})

    def test_no_update_api_and_tamper_detection(self):
        node = self.graph.put_node("Mission", {"goal": "ship"}, PROV)
        snapshot = self.snapshot(_sql(
            "UPDATE nodes SET payload = '{\"goal\":\"tampered\"}' WHERE id = ?", (node.id,)))
        for name in ("update_node", "delete_node", "put_node", "put_edge", "transaction"):
            self.assertFalse(hasattr(snapshot, name), name)
        self.assertFalse(snapshot.verify(node.id))
        self.assertTrue(self.snapshot().verify(node.id))

    def test_supersedes_head(self):
        v1 = self.graph.put_node("Mission", {"goal": "v1"}, PROV)
        v2 = self.graph.put_node("Mission", {"goal": "v2"}, PROV)
        v3 = self.graph.put_node("Mission", {"goal": "v3"}, PROV)
        self.graph.put_edge(v2.id, v1.id, "supersedes")
        self.graph.put_edge(v3.id, v2.id, "supersedes")
        snapshot = self.snapshot()
        self.assertEqual(snapshot.head_of(v1.id).payload["goal"], "v3")
        self.assertEqual(snapshot.head_of(v3.id).payload["goal"], "v3")

    def test_lineage_answers_why_does_this_pr_exist(self):
        idea = self.graph.put_node("Idea", {"text": "fix onboarding"}, PROV)
        convo = self.graph.put_node("Conversation", {"turns": 3}, PROV)
        mission = self.graph.put_node("Mission", {"goal": "fix onboarding flow"}, PROV)
        run = self.graph.put_node("Run", {"adapter": "codex"}, PROV)
        pr = self.graph.put_node("PullRequest", {"url": "https://example/pr/1"}, PROV)
        self.graph.put_edge(convo.id, idea.id, "derived_from")
        self.graph.put_edge(convo.id, mission.id, "proposes")
        self.graph.put_edge(mission.id, run.id, "executed_as")
        self.graph.put_edge(run.id, pr.id, "delivered_as")
        found_types = {step["node"].type for step in self.snapshot().lineage(pr.id)}
        self.assertIn("Idea", found_types)
        self.assertIn("Mission", found_types)
        self.assertIn("Run", found_types)

    def test_derived_edges_are_cache_not_authority(self):
        a = self.graph.put_node("Mission", {"goal": "auth work"}, PROV)
        b = self.graph.put_node("Mission", {"goal": "auth refactor"}, PROV)
        self.graph.put_edge(a.id, b.id, "derived_from", kind="derived",
                            weight=0.91, method="cooccurrence")
        snapshot = self.snapshot()
        self.assertEqual(len(snapshot.neighbors(a.id, direction="out")), 0)
        derived = snapshot.neighbors(a.id, direction="out", kind="derived")
        self.assertEqual(len(derived), 1)
        self.assertEqual((derived[0][0].weight, derived[0][0].method), (0.91, "cooccurrence"))

    def test_taxonomy_is_capped(self):
        # 12: the v1 eleven plus Memory, admitted with its justification
        # recorded in corpus/notes/memory-artifact.md.
        self.assertEqual(len(NODE_TYPES), 12)
        self.assertLessEqual(len(EDGE_TYPES), 10)

    def test_fresh_nodes_are_hash_chained(self):
        first = self.graph.put_node("Idea", {"n": 1}, PROV)
        second = self.graph.put_node("Mission", {"n": 2}, PROV)
        snapshot = self.snapshot()
        rows = snapshot.operational().execute(
            "SELECT digest, chain_hash FROM nodes ORDER BY rowid"
        ).fetchall()
        expected_first = hashlib.sha256(rows[0]["digest"].encode("ascii")).hexdigest()
        expected_second = hashlib.sha256(
            (expected_first + rows[1]["digest"]).encode("ascii")
        ).hexdigest()
        self.assertEqual(rows[0]["chain_hash"], expected_first)
        self.assertEqual(rows[1]["chain_hash"], expected_second)
        self.assertEqual(
            snapshot.verify_integrity()["payload_chain"],
            {"healthy": True, "checked_count": 2, "grandfathered_count": 0,
             "first_break": None},
        )
        self.assertTrue(snapshot.verify(first.id))
        self.assertTrue(snapshot.verify(second.id))

    def test_chain_reports_earliest_content_link_and_null_break(self):
        nodes = [self.graph.put_node("Event", {"n": n}, PROV) for n in range(3)]

        def bad_digest_then_bad_chain(conn):
            conn.execute("UPDATE nodes SET digest='bad' WHERE id=?", (nodes[1].id,))
            conn.execute("UPDATE nodes SET chain_hash='bad' WHERE id=?", (nodes[2].id,))

        report = self.snapshot(bad_digest_then_bad_chain).verify_integrity()["payload_chain"]
        self.assertEqual(report["first_break"], {
            "node_id": nodes[1].id, "reason": "content_digest_mismatch"})
        report = self.snapshot(_sql(
            "UPDATE nodes SET chain_hash=NULL WHERE id=?", (nodes[1].id,))
        ).verify_integrity()["payload_chain"]
        self.assertEqual(report["first_break"], {
            "node_id": nodes[1].id, "reason": "chain_hash_missing"})

    def test_chain_verification_of_an_immutable_snapshot_is_reused(self):
        self.graph.put_node("Event", {"n": 1}, PROV)
        snapshot = self.snapshot()
        with mock.patch(
            "agentos.graph.content_digest", wraps=content_digest,
        ) as digest:
            self.assertTrue(
                snapshot.verify_integrity()["payload_chain"]["healthy"])
            verified_calls = digest.call_count
            self.assertGreater(verified_calls, 0)
            # the recorded proof is served without re-hashing the snapshot
            self.assertTrue(snapshot.last_verified_chain()["healthy"])
            self.assertTrue(snapshot.current_integrity()["healthy"])
            self.assertEqual(digest.call_count, verified_calls)

    def test_mission_events_pages_and_filters_in_sql_order(self):
        mission_a = self.graph.put_node("Mission", {"goal": "a"}, PROV)
        mission_b = self.graph.put_node("Mission", {"goal": "b"}, PROV)
        run_a = self.graph.put_node("Run", {"engine": "stub"}, PROV)
        run_b = self.graph.put_node("Run", {"engine": "stub"}, PROV)
        self.graph.put_edge(mission_a.id, run_a.id, "executed_as")
        self.graph.put_edge(mission_b.id, run_b.id, "executed_as")
        first = self.graph.put_node("Event", {"kind": "wanted", "n": 1}, PROV)
        ignored = self.graph.put_node("Event", {"kind": "other"}, PROV)
        second = self.graph.put_node("Event", {"kind": "wanted", "n": 2}, PROV)
        orphan = self.graph.put_node("Event", {"kind": "wanted", "n": 3}, PROV)
        self.graph.put_edge(run_a.id, first.id, "produced")
        self.graph.put_edge(run_b.id, ignored.id, "produced")
        self.graph.put_edge(run_a.id, second.id, "produced")
        snapshot = self.snapshot()

        page, has_more = snapshot.mission_events(
            limit=1, mission_id=mission_a.id, kind="wanted")
        self.assertEqual([(node.id, mid) for node, mid in page],
                         [(first.id, mission_a.id)])
        self.assertTrue(has_more)
        tail, has_more = snapshot.mission_events(
            after=first.id, limit=1, mission_id=mission_a.id, kind="wanted")
        self.assertEqual([(node.id, mid) for node, mid in tail],
                         [(second.id, mission_a.id)])
        self.assertFalse(has_more)
        self.assertNotIn(orphan.id, [node.id for node, _ in page + tail])
        indexes = {
            row["name"] for row in
            snapshot.operational().execute("PRAGMA index_list(nodes)")
        }
        self.assertIn("nodes_type_id", indexes)

    def test_mission_events_cursor_reaches_beyond_old_100k_ceiling(self):
        mission = self.graph.put_node("Mission", {"goal": "boundary"}, PROV)
        run = self.graph.put_node("Run", {"engine": "stub"}, PROV)
        self.graph.put_edge(mission.id, run.id, "executed_as")
        target = f"{100_000:026d}"
        fill = _bulk_events(f"{index:026d}" for index in range(100_001))

        def filler_and_edge(conn):
            fill(conn)
            conn.execute(
                "INSERT INTO edges(src,dst,type,kind,created_at) VALUES(?,?,?,?,?)",
                (run.id, target, "produced", "asserted", "2026-01-01T00:00:00Z"))

        page, has_more = self.snapshot(filler_and_edge).mission_events(
            after=f"{99_999:026d}", limit=1)
        self.assertEqual([(node.id, mid) for node, mid in page],
                         [(target, mission.id)])
        self.assertFalse(has_more)


class ProducedEventsQueryTest(SnapshotCase):
    """Keyed produced-Event query: predicates run in SQLite, order is set."""

    def test_filters_kind_type_and_assertion_in_sql(self):
        run = self.graph.put_node("Run", {"engine": "stub"}, PROV)
        other = self.graph.put_node("Run", {"engine": "stub"}, PROV)
        wanted_1 = self.graph.put_node("Event", {"kind": "wanted", "n": 1}, PROV)
        wanted_2 = self.graph.put_node("Event", {"kind": "wanted", "n": 2}, PROV)
        off_kind = self.graph.put_node("Event", {"kind": "other"}, PROV)
        non_event = self.graph.put_node("Evidence", {"kind": "wanted"}, PROV)
        derived = self.graph.put_node("Event", {"kind": "wanted", "n": 3}, PROV)
        elsewhere = self.graph.put_node("Event", {"kind": "wanted", "n": 4}, PROV)
        self.graph.put_edge(run.id, wanted_2.id, "produced")
        self.graph.put_edge(run.id, wanted_1.id, "produced")
        self.graph.put_edge(run.id, off_kind.id, "produced")
        self.graph.put_edge(run.id, non_event.id, "produced")
        self.graph.put_edge(run.id, derived.id, "produced",
                            kind="derived", method="test")
        self.graph.put_edge(other.id, elsewhere.id, "produced")
        snapshot = self.snapshot()

        found = snapshot.produced_events(run.id, kind="wanted")
        self.assertEqual([node.id for node in found],
                         [wanted_1.id, wanted_2.id])
        self.assertEqual(snapshot.produced_events(run.id, kind="missing"), [])

    def test_refuses_empty_kind(self):
        with self.assertRaises(GraphError):
            self.snapshot().produced_events("any", kind="")


class BrainSafetyFactQueryTest(SnapshotCase):
    """Keyed Brain safety-fact lookups apply every predicate inside SQLite
    before any row-count bound, so facts stay findable past 100k+ unrelated
    nodes — the volume at which the capped newest-first scans these queries
    replace start losing older facts."""

    TRUST = {"trust_contract_version": 1, "repository_identity": "repo-x",
             "action_class": "retry", "trust_band": "graduating"}
    BRAIN = {"creator": "operator-brain"}
    AUTHORIZATION = "operator_brain.authorization"
    RATIFICATION = "operator_brain.trust_ratification"
    ACTION = "operator_brain.action"

    def _filled(self, *id_sets):
        """A snapshot with raw unrelated Event filler added to the file."""
        edits = [_bulk_events(ids) for ids in id_sets]
        return self.snapshot(lambda conn: [edit(conn) for edit in edits])

    @staticmethod
    def _plan(snapshot, sql, params):
        rows = snapshot.operational().execute(
            "EXPLAIN QUERY PLAN " + sql, params).fetchall()
        return [row["detail"] for row in rows]

    def _trust_params(self):
        event = (self.ACTION, 1, "repo-x", "retry", "graduating")
        decision = ("operator-brain", 1, "repo-x", "retry", "graduating",
                    self.AUTHORIZATION, self.RATIFICATION)
        return (*event, *decision, *decision, *event)

    def test_latest_diagnosis_past_100k_unrelated_nodes(self):
        older = self.graph.put_node("Event", {
            "kind": "operator_brain.recovery_diagnosis",
            "repository_identity": "repo-x", "n": 1}, self.BRAIN)
        target = self.graph.put_node("Event", {
            "kind": "operator_brain.recovery_diagnosis",
            "repository_identity": "repo-x", "n": 2}, self.BRAIN)
        # Newer decoys that each miss exactly one predicate.
        self.graph.put_node("Event", {
            "kind": "operator_brain.recovery_diagnosis",
            "repository_identity": "repo-y", "n": 3}, self.BRAIN)
        self.graph.put_node("Event", {
            "kind": "operator_brain.gate_diagnosis",
            "repository_identity": "repo-x", "n": 4}, self.BRAIN)
        self.graph.put_node("Event", {
            "kind": "operator_brain.recovery_diagnosis",
            "repository_identity": "repo-x", "n": 5}, {"creator": "mallory"})
        snapshot = self._filled(f"ZZ{index:024d}" for index in range(100_001))

        found = snapshot.latest_diagnosis(
            kind_prefix="operator_brain.recovery_diagnosis",
            repository_identity="repo-x", creator="operator-brain")
        self.assertEqual(found.id, target.id)
        self.assertGreater(found.id, older.id)
        # The capped newest-first scan this replaces has already lost it.
        window = snapshot.nodes_of_type("Event", limit=100000)
        self.assertNotIn(target.id, [node.id for node in window])

        plan = self._plan(snapshot, _LATEST_DIAGNOSIS_SQL, (
            "operator_brain.recovery_diagnosis",
            "operator_brain.recovery_diagnosis", "repo-x", "operator-brain"))
        self.assertTrue(any(
            "SEARCH nodes USING INDEX nodes_event_repository_identity" in detail
            for detail in plan), plan)

    def test_authorization_status_executed_past_100k_separation(self):
        decision = self.graph.put_node("Decision", {
            "kind": self.AUTHORIZATION, **self.TRUST}, self.BRAIN)
        answer = self.graph.put_node("Answer", {"choice": "authorize"}, self.BRAIN)
        self.graph.put_edge(answer.id, decision.id, "answers")
        action = self.graph.put_node("Event", {
            "kind": self.ACTION, "authorization_id": decision.id,
            "status": "success", **self.TRUST}, self.BRAIN)
        # Filler ids prefixed with the decision id sort strictly between the
        # decision and the action Event, which carry later ULIDs.
        snapshot = self._filled(
            (f"{decision.id}F{index:019d}" for index in range(100_001)),
            (f"ZZ{index:024d}" for index in range(100_001)))

        status = snapshot.authorization_status(
            decision.id, authorization_kind=self.AUTHORIZATION,
            action_kind=self.ACTION, creator="operator-brain")
        self.assertEqual(status["status"], "executed")
        self.assertEqual(status["decision"].id, decision.id)
        self.assertEqual(status["answer"].id, answer.id)
        self.assertEqual(status["action"].id, action.id)
        window = snapshot.nodes_of_type("Event", limit=100000)
        self.assertNotIn(action.id, [node.id for node in window])

        action_plan = self._plan(snapshot, _AUTHORIZATION_ACTION_SQL, (
            self.ACTION, decision.id, "operator-brain"))
        self.assertTrue(any(
            "SEARCH nodes USING INDEX nodes_event_authorization_id" in detail
            for detail in action_plan), action_plan)

    def test_authorization_status_pending_withdrawn_and_validation(self):
        pending = self.graph.put_node("Decision", {
            "kind": self.AUTHORIZATION, **self.TRUST}, self.BRAIN)
        rejected = self.graph.put_node("Decision", {
            "kind": self.AUTHORIZATION, **self.TRUST}, self.BRAIN)
        reject = self.graph.put_node("Answer", {"choice": "reject"}, self.BRAIN)
        self.graph.put_edge(reject.id, rejected.id, "answers")
        withdrawn = self.graph.put_node("Decision", {
            "kind": self.AUTHORIZATION, **self.TRUST}, self.BRAIN)
        withdrawal = self.graph.put_node(
            "Answer", {"choice": "withdrawn"}, self.BRAIN)
        self.graph.put_edge(withdrawal.id, withdrawn.id, "answers")
        # A derived (non-asserted) answers edge is not Answer-edge validated
        # and must not change the status.
        derived_only = self.graph.put_node("Decision", {
            "kind": self.AUTHORIZATION, **self.TRUST}, self.BRAIN)
        derived_answer = self.graph.put_node(
            "Answer", {"choice": "withdrawn"}, self.BRAIN)
        self.graph.put_edge(derived_answer.id, derived_only.id, "answers",
                            kind="derived", method="test")
        foreign = self.graph.put_node("Decision", {
            "kind": self.AUTHORIZATION, **self.TRUST},
            {"creator": "mallory"})
        not_a_decision = self.graph.put_node("Event", {
            "kind": self.AUTHORIZATION, **self.TRUST}, self.BRAIN)
        snapshot = self.snapshot()

        lookup = lambda node_id: snapshot.authorization_status(
            node_id, authorization_kind=self.AUTHORIZATION,
            action_kind=self.ACTION, creator="operator-brain")
        self.assertEqual(lookup(pending.id)["status"], "pending")
        self.assertIsNone(lookup(pending.id)["answer"])
        # A reject answer without an executed action is still pending.
        self.assertEqual(lookup(rejected.id)["status"], "pending")
        self.assertEqual(lookup(rejected.id)["answer"].id, reject.id)
        self.assertEqual(lookup(withdrawn.id)["status"], "withdrawn")
        derived = lookup(derived_only.id)
        self.assertEqual(derived["status"], "pending")
        self.assertIsNone(derived["answer"])
        # Provenance and type predicates resolve unknown keys to None.
        self.assertIsNone(lookup(foreign.id))
        self.assertIsNone(lookup(not_a_decision.id))
        self.assertIsNone(lookup("01MISSING00000000000000000"))

        decision_plan = self._plan(snapshot, _AUTHORIZATION_DECISION_SQL, (
            pending.id, self.AUTHORIZATION, "operator-brain"))
        self.assertTrue(any(
            "SEARCH nodes USING INDEX" in detail and "(id=?)" in detail
            for detail in decision_plan), decision_plan)
        answer_plan = self._plan(snapshot, _AUTHORIZATION_LATEST_ANSWER_SQL,
                                 (pending.id,))
        self.assertTrue(any(
            "USING INDEX edges_dst" in detail for detail in answer_plan),
            answer_plan)

    def test_trust_judgment_pairs_ordered_past_100k_unrelated_nodes(self):
        d1 = self.graph.put_node("Decision", {
            "kind": self.AUTHORIZATION, **self.TRUST}, self.BRAIN)
        e1a = self.graph.put_node("Event", {
            "kind": self.ACTION, "authorization_id": d1.id,
            "status": "failure", **self.TRUST}, self.BRAIN)
        e1b = self.graph.put_node("Event", {
            "kind": self.ACTION, "authorization_id": d1.id,
            "status": "success", **self.TRUST}, self.BRAIN)
        d2 = self.graph.put_node("Decision", {
            "kind": self.RATIFICATION, **self.TRUST}, self.BRAIN)
        d3 = self.graph.put_node("Decision", {
            "kind": self.AUTHORIZATION, **self.TRUST}, self.BRAIN)
        # Decoys: each misses exactly one keyed predicate.
        self.graph.put_node("Decision", {
            "kind": self.AUTHORIZATION, **self.TRUST,
            "trust_band": "never_graduating"}, self.BRAIN)
        self.graph.put_node("Decision", {
            "kind": self.AUTHORIZATION, **self.TRUST,
            "trust_contract_version": "1"}, self.BRAIN)  # JSON type equality
        self.graph.put_node("Decision", {
            "kind": self.AUTHORIZATION, **self.TRUST}, {"creator": "mallory"})
        self.graph.put_node("Decision", {
            "kind": "operator_brain.other", **self.TRUST}, self.BRAIN)
        self.graph.put_node("Event", {
            "kind": self.ACTION, "authorization_id": d3.id,
            **self.TRUST, "trust_band": "never_graduating"}, self.BRAIN)
        # Unrelated nodes between every pair of judgments and after them.
        snapshot = self._filled(
            (f"{d1.id}F{index:019d}" for index in range(1_000)),
            (f"{e1b.id}F{index:019d}" for index in range(1_000)),
            (f"{d2.id}F{index:019d}" for index in range(1_000)),
            (f"ZZ{index:024d}" for index in range(100_001)))

        pairs = snapshot.trust_judgment_pairs(
            repository_identity="repo-x", action_class="retry",
            trust_band="graduating", trust_contract_version=1,
            decision_kinds=(self.AUTHORIZATION, self.RATIFICATION),
            action_kind=self.ACTION, creator="operator-brain")
        self.assertEqual(
            [(decision.id, event.id if event else None)
             for decision, event in pairs],
            [(d1.id, e1a.id), (d1.id, e1b.id), (d2.id, None), (d3.id, None)])
        window = snapshot.nodes_of_type("Event", limit=100000)
        self.assertNotIn(e1a.id, [node.id for node in window])
        self.assertNotIn(e1b.id, [node.id for node in window])

        plan = self._plan(snapshot, _TRUST_JUDGMENT_PAIRS_SQL, self._trust_params())
        self.assertTrue(any(
            "SEARCH d USING INDEX nodes_decision_trust_key" in detail
            for detail in plan), plan)
        self.assertTrue(any(
            "SEARCH e USING INDEX nodes_event_repository_identity" in detail
            for detail in plan), plan)
        # No branch falls back to a bare node-table scan with Python-side
        # filtering; every scan line is index-backed.
        self.assertFalse(any(
            detail.startswith(("SCAN nodes", "SCAN d", "SCAN e"))
            and "USING" not in detail for detail in plan), plan)

    def test_keyed_lookup_argument_validation(self):
        snapshot = self.snapshot()
        with self.assertRaises(GraphError):
            snapshot.latest_diagnosis(
                kind_prefix="", repository_identity="repo-x",
                creator="operator-brain")
        with self.assertRaises(GraphError):
            snapshot.authorization_status(
                "", authorization_kind=self.AUTHORIZATION,
                action_kind=self.ACTION, creator="operator-brain")
        with self.assertRaises(GraphError):
            snapshot.trust_judgment_pairs(
                repository_identity="repo-x", action_class="retry",
                trust_band="graduating", trust_contract_version="1",
                decision_kinds=(self.AUTHORIZATION, self.RATIFICATION),
                action_kind=self.ACTION, creator="operator-brain")
        with self.assertRaises(GraphError):
            snapshot.trust_judgment_pairs(
                repository_identity="repo-x", action_class="retry",
                trust_band="graduating", trust_contract_version=1,
                decision_kinds=(self.AUTHORIZATION,),
                action_kind=self.ACTION, creator="operator-brain")


class ReadOnlyNodeCacheTest(SnapshotCase):
    """A read-only snapshot is opened ``immutable=1``, so one parse per id
    serves every read of it. The native scoreboard's cold build was
    rebuilding the same immutable nodes thousands of times across its type
    scans and neighbor walks."""

    def setUp(self):
        super().setUp()
        self.run = self.graph.put_node("Run", {"n": 1}, PROV)
        self.event = self.graph.put_node(
            "Event", {"kind": "fixture.readonly", "n": 1}, PROV)
        self.graph.put_edge(self.run.id, self.event.id, "produced")
        self.db = self.export()
        self.g = self._open_readonly()

    def _open_readonly(self):
        graph = Graph.open_readonly(self.db)
        self.addCleanup(graph.close)
        return graph

    @contextmanager
    def _node_builds(self):
        """Count constructions per node id through ``agentos.graph._node``.

        The storage selection contract behind ``iter_type`` binds its own
        ``_node`` at import, so this counts the graph's own row reads. The
        import is forced here rather than inside the patch, where ``iter_type``
        would otherwise first reach for it and bind the counter instead.
        """
        from agentos import graph as graph_module
        from agentos.storage import node_reads

        real = graph_module._node
        self.assertIs(node_reads._node, real)
        counts = {}
        def counting(row):
            counts[row["id"]] = counts.get(row["id"], 0) + 1
            return real(row)

        with mock.patch.object(graph_module, "_node", counting):
            yield counts

    def test_every_read_path_shares_one_construction(self):
        with self._node_builds() as counts:
            reads = [self.g.get(self.event.id), self.g.get(self.event.id)]
            # The scan's own parse happens in agentos.storage.node_reads, which
            # holds its own _node reference; iter_type folds what it yields back
            # onto this snapshot's instance, which identity below proves.
            for _ in range(2):
                reads.extend(
                    node for node in self.g.iter_type("Event")
                    if node.id == self.event.id)
                reads.extend(
                    node for _edge_seen, node in self.g.neighbors(self.run.id))
        self.assertEqual(counts.get(self.event.id, 0), 1)
        self.assertEqual(len(reads), 6)
        for node in reads:
            self.assertIs(node, reads[0])
        fresh = self._open_readonly().get(self.event.id)
        self.assertIsNot(fresh, reads[0])
        self.assertEqual(fresh, reads[0])
        self.assertEqual(fresh.payload, {"kind": "fixture.readonly", "n": 1})

    def test_read_only_cache_is_bounded_by_its_own_limit(self):
        from agentos import graph as graph_module

        self.assertEqual(graph_module.READONLY_NODE_CACHE_LIMIT, 50000)
        ids = [self.graph.put_node("Idea", {"n": i}, PROV).id for i in range(6)]
        graph = self.snapshot()
        with mock.patch.object(graph_module, "READONLY_NODE_CACHE_LIMIT", 3):
            for node_id in ids:
                graph.get(node_id)
                self.assertLessEqual(len(graph._node_cache), 3)
            # Least-recently-used eviction: the newest three survive, and a
            # re-read of the oldest survivor evicts the next one instead.
            self.assertEqual(list(graph._node_cache), ids[-3:])
            graph.get(ids[-3])
            graph.get(ids[0])
            self.assertEqual(list(graph._node_cache),
                             [ids[-1], ids[-3], ids[0]])

    def test_read_only_scan_bounds_and_shares_what_it_yields(self):
        from agentos import graph as graph_module

        ids = [self.graph.put_node("Idea", {"n": i}, PROV).id for i in range(6)]
        graph = self.snapshot()
        with mock.patch.object(graph_module, "READONLY_NODE_CACHE_LIMIT", 3):
            scanned = list(graph.iter_type("Idea", newest_first=False))
            self.assertEqual([node.id for node in scanned], ids)
            self.assertLessEqual(len(graph._node_cache), 3)
        self.assertIs(graph.get(ids[-1]), scanned[-1])


class FrozenPayloadTest(SnapshotCase):
    """Node payload/provenance read from a snapshot are recursively
    immutable: nested dicts are _FrozenDict, nested lists are _FrozenList,
    and any in-place mutation at any depth raises TypeError instead of
    silently corrupting the shared cached object."""

    NESTED_PAYLOAD = {
        "goal": "freeze everything",
        "tags": ["a", "b"],
        "nested": {"items": [1, {"deep": [2, 3]}]},
    }
    NESTED_PROV = {"creator": "test", "chain": [{"step": 1}, {"step": 2}]}

    def _put(self):
        """The node as the snapshot reader returns it."""
        written = self.graph.put_node(
            "Mission", dict(self.NESTED_PAYLOAD), dict(self.NESTED_PROV))
        self.reader = self.snapshot()
        return self.reader.get(written.id)

    def _assert_list_read_only(self, frozen):
        with self.assertRaises(TypeError):
            frozen.append("x")
        with self.assertRaises(TypeError):
            frozen.extend(["x"])
        with self.assertRaises(TypeError):
            frozen.insert(0, "x")
        with self.assertRaises(TypeError):
            frozen.remove(frozen[0])
        with self.assertRaises(TypeError):
            frozen.pop()
        with self.assertRaises(TypeError):
            frozen.clear()
        with self.assertRaises(TypeError):
            frozen.sort()
        with self.assertRaises(TypeError):
            frozen.reverse()
        with self.assertRaises(TypeError):
            frozen[0] = "x"
        with self.assertRaises(TypeError):
            del frozen[0]
        with self.assertRaises(TypeError):
            frozen += ["x"]
        with self.assertRaises(TypeError):
            frozen *= 2

    def test_read_result_is_recursively_immutable(self):
        node = self._put()
        self.assertIs(type(node.payload), _FrozenDict)
        self.assertIs(type(node.provenance), _FrozenDict)
        with self.assertRaises(TypeError):
            node.payload["goal"] = "mutated"
        with self.assertRaises(TypeError):
            node.provenance["creator"] = "evil"
        # Nested lists (and lists inside nested dicts) are frozen at any depth.
        self.assertIs(type(node.payload["tags"]), _FrozenList)
        self.assertIs(type(node.payload["nested"]), _FrozenDict)
        self.assertIs(type(node.payload["nested"]["items"]), _FrozenList)
        self.assertIs(type(node.payload["nested"]["items"][1]), _FrozenDict)
        self.assertIs(
            type(node.payload["nested"]["items"][1]["deep"]), _FrozenList)
        self.assertIs(type(node.provenance["chain"]), _FrozenList)
        self._assert_list_read_only(node.payload["tags"])
        self._assert_list_read_only(node.payload["nested"]["items"])
        self._assert_list_read_only(node.payload["nested"]["items"][1]["deep"])
        self._assert_list_read_only(node.provenance["chain"])
        with self.assertRaises(TypeError):
            node.payload["nested"]["items"][1]["deep"] = "mutated"
        # Reads are unaffected.
        self.assertEqual(node.payload, self.NESTED_PAYLOAD)
        self.assertEqual(node.provenance, self.NESTED_PROV)

    def test_cached_read_result_is_recursively_immutable(self):
        first = self._put()
        second = self.reader.get(first.id)
        self.assertIs(first, second)
        with self.assertRaises(TypeError):
            first.payload["goal"] = "mutated"
        with self.assertRaises(TypeError):
            first.provenance["creator"] = "evil"
        self._assert_list_read_only(first.payload["tags"])
        self._assert_list_read_only(first.payload["nested"]["items"])
        self._assert_list_read_only(first.provenance["chain"])
        # The shared cached object was never corrupted.
        self.assertEqual(second.payload, self.NESTED_PAYLOAD)
        self.assertEqual(second.provenance, self.NESTED_PROV)

    def test_frozen_list_parity_with_plain_list(self):
        node = self._put()
        frozen = node.payload["tags"]
        plain = ["a", "b"]
        self.assertEqual(frozen, plain)
        self.assertEqual(plain, frozen)
        self.assertIsInstance(frozen, list)
        self.assertEqual(json.dumps(frozen), json.dumps(plain))
        self.assertEqual(canonical_json(frozen), canonical_json(plain))
        nested_frozen = node.payload["nested"]["items"]
        nested_plain = [1, {"deep": [2, 3]}]
        self.assertEqual(nested_frozen, nested_plain)
        self.assertEqual(json.dumps(nested_frozen, sort_keys=True),
                         json.dumps(nested_plain, sort_keys=True))
        self.assertEqual(canonical_json(node.payload),
                         canonical_json(self.NESTED_PAYLOAD))

    def test_deepcopy_returns_plain_mutable_structures(self):
        node = self._put()
        for frozen, original in (
            (node.payload, self.NESTED_PAYLOAD),
            (node.provenance, self.NESTED_PROV),
        ):
            thawed = copy.deepcopy(frozen)
            self.assertIs(type(thawed), dict)
            self.assertEqual(thawed, original)
            for value in thawed.values():
                self.assertNotIsInstance(value, (_FrozenDict, _FrozenList))
        payload_copy = copy.deepcopy(node.payload)
        self.assertIs(type(payload_copy["tags"]), list)
        self.assertIs(type(payload_copy["nested"]), dict)
        self.assertIs(type(payload_copy["nested"]["items"]), list)
        self.assertIs(type(payload_copy["nested"]["items"][1]["deep"]), list)
        # The thawed copy is freely mutable; the frozen original is unchanged.
        payload_copy["tags"].append("c")
        payload_copy["nested"]["items"][1]["deep"][0] = 99
        payload_copy["goal"] = "changed"
        self.assertEqual(node.payload, self.NESTED_PAYLOAD)
        prov_copy = copy.deepcopy(node.provenance)
        prov_copy["chain"].append({"step": 3})
        self.assertEqual(node.provenance, self.NESTED_PROV)
        # Shallow copies are plain containers too.
        self.assertIs(type(copy.copy(node.payload["tags"])), list)
        self.assertIs(type(copy.copy(node.payload)), dict)

    def test_pickle_round_trip_returns_plain_mutable_structures(self):
        node = self._put()
        for frozen, original in (
            (node.payload, self.NESTED_PAYLOAD),
            (node.provenance, self.NESTED_PROV),
        ):
            restored = pickle.loads(pickle.dumps(frozen))
            self.assertIs(type(restored), dict)
            self.assertEqual(restored, original)
        restored = pickle.loads(pickle.dumps(node.payload))
        self.assertIs(type(restored["tags"]), list)
        self.assertIs(type(restored["nested"]), dict)
        self.assertIs(type(restored["nested"]["items"]), list)
        self.assertIs(type(restored["nested"]["items"][1]["deep"]), list)
        restored["tags"].append("c")
        restored["nested"]["items"][1]["deep"].append(4)
        bare = pickle.loads(pickle.dumps(node.payload["tags"]))
        self.assertIs(type(bare), list)
        self.assertEqual(bare, ["a", "b"])
        bare.append("c")
        self.assertEqual(node.payload, self.NESTED_PAYLOAD)

    def test_digest_stability_between_write_and_snapshot_read(self):
        written = self.graph.put_node(
            "Mission", dict(self.NESTED_PAYLOAD), dict(self.NESTED_PROV))
        snapshot = self.snapshot()
        fetched = snapshot.get(written.id)
        self.assertEqual(written.digest, fetched.digest)
        self.assertEqual(fetched.digest, content_digest(self.NESTED_PAYLOAD))
        # Freezing changes neither canonical serialization nor the digest
        # recomputed from the frozen structures.
        self.assertEqual(canonical_json(fetched.payload),
                         canonical_json(self.NESTED_PAYLOAD))
        self.assertEqual(canonical_json(fetched.provenance),
                         canonical_json(self.NESTED_PROV))
        self.assertEqual(content_digest(fetched.payload), fetched.digest)
        self.assertTrue(snapshot.verify(written.id))


class FreezeParityTest(unittest.TestCase):
    """Hermetic _freeze output parity with the previous implementation."""

    class _DictSub(dict):
        pass

    class _ListSub(list):
        pass

    def _previous_freeze(self, value):
        # Copy of agentos.graph._freeze before the comprehension rewrite.
        if isinstance(value, dict):
            return _FrozenDict(
                (key, self._previous_freeze(item))
                for key, item in value.items())
        if isinstance(value, list):
            return _FrozenList(self._previous_freeze(item) for item in value)
        return value

    def _payloads(self):
        return (
            {"outer": [{"inner": {"k": "v"}}, {"n": [1, 2]}]},
            {},
            [],
            {"empty_dict": {}, "empty_list": []},
            None,
            True,
            False,
            0,
            1,
            -3,
            0.0,
            2.5,
            "",
            "text",
            {
                "none": None,
                "flag": True,
                "off": False,
                "count": 7,
                "ratio": 1.25,
                "label": "ok",
                "nested": [{"deep": [None, False, 0, 0.5, "s"]}],
            },
            self._DictSub(a=1, inner=self._DictSub(b=2)),
            self._ListSub([1, self._ListSub([2, 3]), {"x": self._ListSub()}]),
            self._DictSub(items=self._ListSub([self._DictSub(n=1), []])),
        )

    def _assert_same_tree(self, actual, expected):
        self.assertIs(type(actual), type(expected))
        if isinstance(expected, dict):
            self.assertEqual(list(actual.keys()), list(expected.keys()))
            for key in expected:
                self._assert_same_tree(actual[key], expected[key])
            return
        if isinstance(expected, list):
            self.assertEqual(len(actual), len(expected))
            for actual_item, expected_item in zip(actual, expected):
                self._assert_same_tree(actual_item, expected_item)
            return
        self.assertEqual(actual, expected)

    def _assert_frozen_containers(self, value):
        if isinstance(value, dict):
            self.assertIs(type(value), _FrozenDict)
            for item in value.values():
                self._assert_frozen_containers(item)
        elif isinstance(value, list):
            self.assertIs(type(value), _FrozenList)
            for item in value:
                self._assert_frozen_containers(item)

    def _assert_readonly(self, value):
        if type(value) is _FrozenDict:
            with self.assertRaises(TypeError):
                value["__mut__"] = True
            with self.assertRaises(TypeError):
                value.clear()
            for item in value.values():
                self._assert_readonly(item)
        elif type(value) is _FrozenList:
            with self.assertRaises(TypeError):
                value.append("x")
            with self.assertRaises(TypeError):
                value[0] = "x"
            for item in value:
                self._assert_readonly(item)

    def test_freeze_matches_previous_implementation(self):
        for payload in self._payloads():
            with self.subTest(payload=payload):
                actual = _freeze(payload)
                expected = self._previous_freeze(payload)
                self.assertEqual(actual, expected)
                self._assert_same_tree(actual, expected)
                self._assert_frozen_containers(actual)
                self._assert_readonly(actual)
                self.assertEqual(actual, expected)


class EnvelopeEdgeChainTest(SnapshotCase):
    def test_envelope_chain_detects_node_metadata_tamper_that_payload_chain_misses(self):
        node = self.graph.put_node("Idea", {"payload": "untouched"}, PROV)
        self.graph.put_node("Mission", {"payload": "second"}, PROV)
        before = self.snapshot().verify_integrity()
        self.assertTrue(before["payload_chain"]["healthy"])
        self.assertTrue(before["envelope_chain"]["healthy"])
        # mutate type in the snapshot file (payload untouched)
        tampered = self.snapshot(_sql("UPDATE nodes SET type='Mission' WHERE id=?", (node.id,)))
        # payload chain still healthy
        self.assertTrue(tampered.verify(node.id))
        aggregate = tampered.verify_integrity()
        self.assertTrue(aggregate["payload_chain"]["healthy"])
        # envelope chain detects the metadata tamper
        report = aggregate["envelope_chain"]
        self.assertFalse(report["healthy"])
        self.assertIsNotNone(report["first_break"])
        # a schema_version tamper is detected too
        report2 = self.snapshot(_sql(
            "UPDATE nodes SET schema_version=999 WHERE id=?", (node.id,))
        ).verify_integrity()["envelope_chain"]
        self.assertFalse(report2["healthy"])

    def test_edge_chain_detects_asserted_edge_insertion(self):
        a = self.graph.put_node("Idea", {"n": 1}, PROV)
        b = self.graph.put_node("Mission", {"n": 2}, PROV)
        c = self.graph.put_node("Event", {"n": 3}, PROV)
        self.graph.put_edge(a.id, b.id, "proposes")
        self.graph.put_edge(b.id, c.id, "derived_from")
        self.assertTrue(self.snapshot().verify_integrity()["edge_chain"]["healthy"])
        # an extra asserted edge without commitment/chain_hash
        report = self.snapshot(_sql(
            "INSERT INTO edges(src, dst, type, kind, created_at) VALUES(?,?,?,?,?)",
            (a.id, c.id, "proposes", "asserted", "2026-01-01T00:00:00.000Z"),
        )).verify_integrity()["edge_chain"]
        self.assertFalse(report["healthy"])
        self.assertIsNotNone(report["first_break"])

    def test_edge_chain_detects_asserted_edge_deletion(self):
        a = self.graph.put_node("Idea", {"n": 1}, PROV)
        b = self.graph.put_node("Mission", {"n": 2}, PROV)
        c = self.graph.put_node("Event", {"n": 3}, PROV)
        e1 = self.graph.put_edge(a.id, b.id, "proposes")
        self.graph.put_edge(b.id, c.id, "derived_from")
        self.assertTrue(self.snapshot().verify_integrity()["edge_chain"]["healthy"])
        # delete the first asserted edge (not the tail) so the chain breaks
        report = self.snapshot(_sql("DELETE FROM edges WHERE id=?", (e1.id,))
                               ).verify_integrity()["edge_chain"]
        self.assertFalse(report["healthy"])
        self.assertIsNotNone(report["first_break"])

    def test_edge_chain_detects_asserted_edge_reorder(self):
        a = self.graph.put_node("Idea", {"n": 1}, PROV)
        b = self.graph.put_node("Mission", {"n": 2}, PROV)
        c = self.graph.put_node("Event", {"n": 3}, PROV)
        self.graph.put_edge(a.id, b.id, "proposes")
        self.graph.put_edge(b.id, c.id, "derived_from")

        def distinct_stamps(conn):
            # Rewrite both edges with distinct timestamps and valid
            # commitments, so the swap below is the only defect.
            rows = conn.execute(
                "SELECT * FROM edges WHERE kind='asserted' ORDER BY rowid").fetchall()
            self.assertEqual(len(rows), 2)
            previous = ""
            for row, stamp in zip(rows, ("2026-01-01T00:00:00.000Z", "2026-01-01T00:00:00.001Z")):
                commitment = _edge_commitment(row["src"], row["dst"], row["type"], row["kind"],
                                              row["weight"], row["method"], stamp)
                previous = _edge_chain_hash(previous, commitment)
                conn.execute("UPDATE edges SET created_at=?, commitment=?, chain_hash=? WHERE id=?",
                             (stamp, commitment, previous, row["id"]))
            return rows

        self.assertTrue(self.snapshot(distinct_stamps).verify_integrity()["edge_chain"]["healthy"])

        def swapped(conn):
            rows = distinct_stamps(conn)
            conn.execute("UPDATE edges SET created_at=? WHERE id=?",
                         ("2026-01-01T00:00:00.001Z", rows[0]["id"]))
            conn.execute("UPDATE edges SET created_at=? WHERE id=?",
                         ("2026-01-01T00:00:00.000Z", rows[1]["id"]))

        self.assertFalse(self.snapshot(swapped).verify_integrity()["edge_chain"]["healthy"])

    def test_edge_chain_detects_asserted_edge_field_mutation(self):
        a = self.graph.put_node("Idea", {"n": 1}, PROV)
        b = self.graph.put_node("Mission", {"n": 2}, PROV)
        c = self.graph.put_node("Event", {"n": 3}, PROV)
        asserted = self.graph.put_edge(a.id, b.id, "proposes", kind="asserted")
        derived = self.graph.put_edge(b.id, c.id, "derived_from", kind="derived",
                                      weight=0.5, method="cooccurrence")
        self.assertTrue(self.snapshot().verify_integrity()["edge_chain"]["healthy"])
        # mutating an asserted edge's weight is flagged
        report = self.snapshot(_sql("UPDATE edges SET weight=? WHERE id=?", (0.99, asserted.id))
                               ).verify_integrity()["edge_chain"]
        self.assertFalse(report["healthy"])
        # derived edges are non-authoritative: mutating one is not
        report2 = self.snapshot(_sql("UPDATE edges SET weight=? WHERE id=?", (0.99, derived.id))
                                ).verify_integrity()["edge_chain"]
        self.assertTrue(report2["healthy"])
        self.assertIsNone(report2["first_break"])

    def test_envelope_and_edge_commitments_use_distinct_domains_and_versions(self):
        import agentos.graph as gmod
        from agentos.graph import (
            _envelope_commitment, ENVELOPE_COMMITMENT_VERSION,
            EDGE_COMMITMENT_VERSION, SCHEMA_VERSION, _envelope_chain_hash,
        )
        # independent version tags from SCHEMA_VERSION
        self.assertNotEqual(ENVELOPE_COMMITMENT_VERSION, SCHEMA_VERSION)
        self.assertNotEqual(EDGE_COMMITMENT_VERSION, SCHEMA_VERSION)
        # distinct domain separation
        self.assertNotEqual(gmod._ENVELOPE_DOMAIN, gmod._EDGE_DOMAIN)
        self.assertNotEqual(gmod._ENVELOPE_CHAIN_DOMAIN, gmod._EDGE_CHAIN_DOMAIN)
        # identical field content hashed under each domain never collides
        created = "2026-01-01T00:00:00.000Z"
        env = _envelope_commitment(
            "01AAAAAAAAAAAAAAAAAAAAAAAA", "Idea", 1, "sha256:deadbeef", {"creator": "test"}, created)
        edge = _edge_commitment(
            "01AAAAAAAAAAAAAAAAAAAAAAAA", "01BBBBBBBBBBBBBBBBBBBBBBBB",
            "derived_from", "asserted", None, None, created)
        self.assertNotEqual(env, edge)
        self.assertNotEqual(
            _envelope_chain_hash("", env), _edge_chain_hash("", env))

    def test_fresh_nodes_and_edges_carry_commitments_and_grandfathered_prefix(self):
        n1 = self.graph.put_node("Idea", {"n": 1}, PROV)
        n2 = self.graph.put_node("Mission", {"n": 2}, PROV)
        a = self.graph.put_node("Event", {"k": 1}, PROV)
        self.graph.put_edge(n1.id, a.id, "proposes", kind="asserted")
        self.graph.put_edge(a.id, n2.id, "derived_from", kind="derived",
                            weight=0.1, method="cooccurrence")
        snapshot = self.snapshot()
        for row in snapshot.operational().execute(
                "SELECT envelope_commitment, envelope_chain_hash FROM nodes ORDER BY rowid"):
            self.assertIsNotNone(row["envelope_commitment"])
            self.assertIsNotNone(row["envelope_chain_hash"])
        env_report = snapshot.verify_integrity()["envelope_chain"]
        self.assertTrue(env_report["healthy"])
        self.assertEqual(env_report["grandfathered_count"], 0)
        self.assertEqual(env_report["checked_count"], 3)
        # asserted edges carry commitments, derived do not
        for r in snapshot.operational().execute(
                "SELECT kind, commitment, chain_hash FROM edges ORDER BY rowid"):
            if r["kind"] == "asserted":
                self.assertIsNotNone(r["commitment"])
                self.assertIsNotNone(r["chain_hash"])
            else:
                self.assertIsNone(r["commitment"])
                self.assertIsNone(r["chain_hash"])
        self.assertTrue(snapshot.verify_integrity()["edge_chain"]["healthy"])
        # a schema-v1 prefix ahead of the chained rows is grandfathered
        legacy = self.snapshot(_legacy_prefix).verify_integrity()
        for dimension, checked in (("envelope_chain", 3), ("edge_chain", 1)):
            report = legacy[dimension]
            self.assertEqual(report["grandfathered_count"], 1, dimension)
            self.assertEqual(report["checked_count"], checked, dimension)


class VerifyIntegrityAggregateTest(SnapshotCase):
    def test_healthy_aggregate_carries_a_full_report_per_component(self):
        a = self.graph.put_node("Idea", {"n": 1}, PROV)
        b = self.graph.put_node("Mission", {"n": 2}, PROV)
        self.graph.put_edge(a.id, b.id, "proposes", kind="asserted")
        self.graph.put_edge(a.id, b.id, "derived_from", kind="derived",
                            weight=0.5, method="cooccurrence")
        aggregate = self.snapshot().verify_integrity()
        self.assertTrue(aggregate["healthy"])
        self.assertIsNone(aggregate["first_break"])
        # every component is a whole per-dimension report, not just a verdict:
        # both nodes on each node chain, the one asserted edge on the edge
        # chain, and the derived edge counted nowhere
        for dimension, checked in (
            ("payload_chain", 2), ("envelope_chain", 2), ("edge_chain", 1),
        ):
            self.assertEqual(
                aggregate[dimension],
                {"healthy": True, "checked_count": checked,
                 "grandfathered_count": 0, "first_break": None},
                dimension,
            )

    def test_payload_only_corruption_names_payload_chain(self):
        node = self.graph.put_node("Idea", {"n": 1}, PROV)
        self.graph.put_node("Mission", {"n": 2}, PROV)
        # chain_hash is not part of the envelope commitment, so only the
        # payload chain can break here
        aggregate = self.snapshot(_sql(
            "UPDATE nodes SET chain_hash='bogus' WHERE id=?", (node.id,))).verify_integrity()
        self.assertFalse(aggregate["healthy"])
        self.assertFalse(aggregate["payload_chain"]["healthy"])
        self.assertTrue(aggregate["envelope_chain"]["healthy"])
        self.assertTrue(aggregate["edge_chain"]["healthy"])
        self.assertEqual(aggregate["first_break"]["dimension"], "payload_chain")
        self.assertEqual(aggregate["first_break"]["node_id"], node.id)
        self.assertEqual(aggregate["first_break"]["reason"],
                         "chain_hash_mismatch")
        # the component keeps its own report shape: the same break without
        # the aggregate's dimension tag
        component = aggregate["payload_chain"]
        self.assertEqual(component["first_break"],
                         {"node_id": node.id, "reason": "chain_hash_mismatch"})

    def test_envelope_only_corruption_names_envelope_chain(self):
        node = self.graph.put_node("Idea", {"n": 1}, PROV)
        aggregate = self.snapshot(_sql(
            "UPDATE nodes SET type='Mission' WHERE id=?", (node.id,))).verify_integrity()
        self.assertFalse(aggregate["healthy"])
        self.assertTrue(aggregate["payload_chain"]["healthy"])
        self.assertFalse(aggregate["envelope_chain"]["healthy"])
        self.assertTrue(aggregate["edge_chain"]["healthy"])
        self.assertEqual(aggregate["first_break"]["dimension"],
                         "envelope_chain")
        self.assertEqual(aggregate["first_break"]["node_id"], node.id)
        self.assertEqual(aggregate["first_break"]["reason"],
                         "envelope_commitment_mismatch")

    def test_asserted_edge_only_corruption_names_edge_chain(self):
        a = self.graph.put_node("Idea", {"n": 1}, PROV)
        b = self.graph.put_node("Mission", {"n": 2}, PROV)
        self.graph.put_edge(a.id, b.id, "proposes", kind="asserted")
        # a second asserted edge with no commitment breaks only the edge chain
        aggregate = self.snapshot(_sql(
            "INSERT INTO edges(src, dst, type, kind, created_at) VALUES(?,?,?,?,?)",
            (b.id, a.id, "proposes", "asserted", "2026-01-01T00:00:00.000Z"),
        )).verify_integrity()
        self.assertFalse(aggregate["healthy"])
        self.assertTrue(aggregate["payload_chain"]["healthy"])
        self.assertTrue(aggregate["envelope_chain"]["healthy"])
        self.assertFalse(aggregate["edge_chain"]["healthy"])
        self.assertEqual(aggregate["first_break"]["dimension"], "edge_chain")
        self.assertIn("edge_id", aggregate["first_break"])
        self.assertEqual(aggregate["first_break"]["reason"],
                         "edge_chain_hash_missing")

    def test_combined_corruption_names_earliest_dimension(self):
        first = self.graph.put_node("Idea", {"n": 1}, PROV)
        second = self.graph.put_node("Mission", {"n": 2}, PROV)
        self.graph.put_edge(first.id, second.id, "proposes", kind="asserted")

        def three_breaks(conn):
            # payload chain breaks at row 0, envelope at row 1, edge chain too
            conn.execute("UPDATE nodes SET chain_hash='bogus' WHERE id=?", (first.id,))
            conn.execute("UPDATE nodes SET type='Event' WHERE id=?", (second.id,))
            conn.execute(
                "INSERT INTO edges(src, dst, type, kind, created_at) VALUES(?,?,?,?,?)",
                (second.id, first.id, "proposes", "asserted", "2026-01-01T00:00:00.000Z"))

        aggregate = self.snapshot(three_breaks).verify_integrity()
        self.assertFalse(aggregate["healthy"])
        self.assertFalse(aggregate["payload_chain"]["healthy"])
        self.assertFalse(aggregate["envelope_chain"]["healthy"])
        self.assertFalse(aggregate["edge_chain"]["healthy"])
        self.assertEqual(aggregate["first_break"]["dimension"], "payload_chain")
        self.assertEqual(aggregate["first_break"]["node_id"], first.id)

    def test_derived_edge_tamper_does_not_flip_aggregate(self):
        a = self.graph.put_node("Idea", {"n": 1}, PROV)
        b = self.graph.put_node("Mission", {"n": 2}, PROV)
        self.graph.put_edge(a.id, b.id, "proposes", kind="asserted")
        derived = self.graph.put_edge(a.id, b.id, "derived_from", kind="derived",
                                      weight=0.5, method="cooccurrence")
        aggregate = self.snapshot(_sql(
            "UPDATE edges SET weight=? WHERE id=?", (0.99, derived.id))).verify_integrity()
        self.assertTrue(aggregate["healthy"])
        self.assertIsNone(aggregate["first_break"])
        self.assertTrue(aggregate["edge_chain"]["healthy"])

    def test_schema_v1_grandfathered_rows_verify_healthy_through_aggregate(self):
        new = self.graph.put_node("Mission", {"new": True}, PROV)
        other = self.graph.put_node("Idea", {"other": True}, PROV)
        self.graph.put_edge(new.id, other.id, "derived_from")
        aggregate = self.snapshot(_legacy_prefix).verify_integrity()
        self.assertTrue(aggregate["healthy"])
        self.assertIsNone(aggregate["first_break"])
        for dimension, checked in (("payload_chain", 2), ("envelope_chain", 2), ("edge_chain", 1)):
            self.assertTrue(aggregate[dimension]["healthy"])
            self.assertEqual(aggregate[dimension]["grandfathered_count"], 1)
            self.assertEqual(aggregate[dimension]["checked_count"], checked)

    def test_single_node_scan_feeds_both_chain_reports(self):
        for i in range(3):
            self.graph.put_node("Idea", {"n": i}, PROV)
        a = self.graph.put_node("Mission", {"n": 3}, PROV)
        b = self.graph.put_node("Event", {"n": 4}, PROV)
        self.graph.put_edge(a.id, b.id, "proposes", kind="asserted")
        snapshot = self.snapshot()
        statements: list[str] = []
        snapshot._conn.set_trace_callback(statements.append)
        try:
            import agentos.graph as graph_module
            with mock.patch.object(
                graph_module, "content_digest",
                wraps=graph_module.content_digest,
            ) as digest_spy:
                aggregate = snapshot.verify_integrity()
        finally:
            snapshot._conn.set_trace_callback(None)
        self.assertTrue(aggregate["healthy"])
        node_reads = [
            sql for sql in statements
            if "FROM nodes" in sql and sql.lstrip().upper().startswith("SELECT")
        ]
        edge_reads = [
            sql for sql in statements
            if "FROM edges" in sql and sql.lstrip().upper().startswith("SELECT")
        ]
        # one ordered nodes read feeds both the payload and envelope chains
        self.assertEqual(len(node_reads), 1)
        self.assertEqual(len(edge_reads), 1)
        # each row's payload digest is computed once, not once per chain
        self.assertEqual(digest_spy.call_count, 5)


class IntegrityObservationBackoffTest(unittest.TestCase):
    """A walk that outruns its cadence must defer the next one.

    The cadence is measured from the schedule, so before this a walk longer
    than the cadence was eligible again the moment it finished: on 2026-09-16
    full walks of 94k nodes took over two minutes each under load, ran back to
    back, and starved every other read until the product API answered 503 for
    a quarter of an hour."""

    def test_full_walks_are_an_hourly_event_not_a_per_minute_one(self):
        from agentos.storage import integrity_background as module
        self.assertEqual(module.FULL_WALK_SECONDS, 3600)
        self.assertGreater(module.FULL_WALK_SECONDS, module.INTERVAL_SECONDS)

    def _observations(self):
        from agentos.storage import integrity_background
        return integrity_background.Observations(), integrity_background

    def test_slow_walk_defers_the_next_by_its_own_duration(self):
        observations, module = self._observations()
        clock = [1000.0]
        reader = mock.Mock()
        reader.graph.scope.workspace = 'workspace'
        reader.observe.side_effect = lambda observer: clock.__setitem__(0, clock[0] + module.FULL_WALK_SECONDS * 2.5)
        with mock.patch.object(module.time, "monotonic", lambda: clock[0]):
            observations._refresh(reader)
        deferred = observations.next_at["workspace"]
        self.assertGreater(deferred - clock[0], module.FULL_WALK_SECONDS * 2)

    def test_fast_walk_keeps_the_ordinary_interval(self):
        observations, module = self._observations()
        clock = [2000.0]
        reader = mock.Mock()
        reader.graph.scope.workspace = 'workspace'
        reader.observe.side_effect = lambda observer: clock.__setitem__(0, clock[0] + module.INTERVAL_SECONDS / 2)
        with mock.patch.object(module.time, "monotonic", lambda: clock[0]):
            observations._refresh(reader)
        self.assertEqual(observations.next_at['workspace'] - clock[0], module.INTERVAL_SECONDS)

    def test_a_closed_observer_schedules_nothing(self):
        observations, module = self._observations()
        observations.closed = True
        clock = [3000.0]
        reader = mock.Mock()
        reader.graph.scope.workspace = 'workspace'
        with mock.patch.object(module.time, "monotonic", lambda: clock[0]):
            observations._refresh(reader)
        self.assertEqual(observations.next_at, {})


class LastVerifiedIntegrityTest(SnapshotCase):
    """The cheap aggregate read: reuse the last completed proof when there
    is one, verify exactly once when there is not."""

    def test_cold_cache_verifies_once_and_returns_the_aggregate(self):
        a = self.graph.put_node("Idea", {"n": 1}, PROV)
        b = self.graph.put_node("Mission", {"n": 2}, PROV)
        self.graph.put_edge(a.id, b.id, "proposes", kind="asserted")
        snapshot = self.snapshot()
        self.assertEqual(snapshot.last_verified_integrity(),
                         snapshot.verify_integrity())

    def test_cold_cache_sees_envelope_and_edge_only_corruption(self):
        node = self.graph.put_node("Idea", {"n": 1}, PROV)
        report = self.snapshot(_sql(
            "UPDATE nodes SET type='Mission' WHERE id=?", (node.id,))).last_verified_integrity()
        self.assertFalse(report["healthy"])
        self.assertTrue(report["payload_chain"]["healthy"])
        self.assertEqual(report["first_break"]["dimension"], "envelope_chain")

    def test_warm_cache_is_reused_without_rescanning(self):
        self.graph.put_node("Idea", {"n": 1}, PROV)
        snapshot = self.snapshot()
        warm = snapshot.verify_integrity()
        with mock.patch.object(
            snapshot, "verify_integrity",
            side_effect=AssertionError("re-verified a cached aggregate"),
        ):
            self.assertEqual(snapshot.last_verified_integrity(), warm)

    def test_returned_report_is_detached_from_the_cache(self):
        self.graph.put_node("Idea", {"n": 1}, PROV)
        snapshot = self.snapshot()
        first = snapshot.last_verified_integrity()
        first["healthy"] = False
        first["payload_chain"]["healthy"] = False
        self.assertTrue(snapshot.last_verified_integrity()["healthy"])
        self.assertTrue(
            snapshot.last_verified_integrity()["payload_chain"]["healthy"])


def _raw_proof(healthy=True, checked=1):
    dimension = {"healthy": healthy, "checked_count": checked, "grandfathered_count": 0}
    return {"healthy": healthy, "head_equal": healthy, "payload_chain": dimension,
            "envelope_chain": dict(dimension), "edge_chain": dict(dimension)}


class _Query:
    def __init__(self, row):
        self._row = row

    def fetchone(self):
        return self._row


class _SnapshotConn:
    def __init__(self, token=(1, 1, 0), complete=True):
        self.token, self.complete = token, complete

    def execute(self, sql, params=None):
        text = " ".join(sql.split())
        if "workspace_visibility_complete" in text:
            return _Query({"complete": self.complete})
        if "journal_heads" in text:
            return _Query({"position": self.token[0], "node_position": self.token[1],
                           "edge_position": self.token[2]})
        if "clock_timestamp" in text:
            return _Query({"at": "t"})
        return _Query({})


class _SnapshotDatabase:
    def __init__(self, observations, conn):
        self.cache_identity = "db"
        self.transaction_active = False
        self.integrity_observations = observations
        self.conn = conn

    @contextmanager
    def read_snapshot(self, scope):
        yield self.conn

    @contextmanager
    def transaction(self, scope, **kwargs):
        yield self.conn


def _integrity_reader(observations, conn=None, *, scope=None, project=None, database=None):
    from agentos.storage.database import Scope
    from agentos.storage.integrity import IntegrityReader

    scope = scope or Scope(uuid.uuid4(), uuid.uuid4())
    project = project or uuid.uuid4()
    database = database or _SnapshotDatabase(observations, conn or _SnapshotConn())
    return IntegrityReader(SimpleNamespace(database=database, scope=scope, project=project)), database, scope, project


class ObservationScheduleTest(unittest.TestCase):
    def test_retry_after_uses_the_longer_of_interval_and_duration(self):
        from agentos.storage.integrity_background import retry_after

        self.assertEqual(retry_after(150, 60), 150)
        self.assertEqual(retry_after(10, 60), 60)
        self.assertEqual(retry_after(60, 60), 60)
        self.assertEqual(retry_after(0, 60), 60)

    def test_refresh_action_selects_verify_extend_skip_and_hold(self):
        from agentos.storage.integrity_background import refresh_action

        token, later = (1, 1, 0), (1, 2, 0)
        self.assertEqual(refresh_action(None, token, 10), "verify")
        self.assertEqual(refresh_action({"full_at": 10, "token": token}, token, 10), "skip")
        self.assertEqual(refresh_action({"full_at": 10}, token, 10), "hold")
        self.assertEqual(refresh_action({"full_at": 0, "token": token}, token, 3600), "verify")
        self.assertEqual(refresh_action(
            {"full_at": 10, "token": token, "healthy": True, "state": object()}, later, 20), "extend")
        self.assertEqual(refresh_action(
            {"full_at": 10, "token": token, "healthy": False, "state": None}, later, 20), "hold")
        self.assertEqual(refresh_action(
            {"full_at": 10, "token": token, "healthy": True}, later, 20), "hold")

    def _reader(self, observe=None):
        reader = mock.Mock()
        reader.graph.scope.workspace = uuid.uuid4()
        if observe is not None:
            reader.observe.side_effect = observe
        return reader

    def _refresh_with_clock(self, duration, observe=None):
        from agentos.storage import integrity_background as module

        clock = [1000.0]
        reader = self._reader(observe or (lambda observer: clock.__setitem__(0, clock[0] + duration)))
        with mock.patch.object(module.time, "monotonic", side_effect=lambda: clock[0]):
            obs = module.Observations()
            obs._refresh(reader)
        return obs, reader.graph.scope.workspace, clock[0]

    def test_slow_success_delays_by_duration(self):
        obs, workspace, finished = self._refresh_with_clock(150)
        self.assertEqual(obs.next_at[workspace], finished + 150)

    def test_fast_success_waits_the_interval(self):
        obs, workspace, finished = self._refresh_with_clock(10)
        self.assertEqual(obs.next_at[workspace], finished + 60)

    def test_failed_slow_attempt_still_delays_by_duration(self):
        from agentos.storage import integrity_background as module

        clock = [1000.0]

        def observe(observer):
            clock[0] += 150
            raise RuntimeError("scan failed")

        reader = self._reader(observe)
        with mock.patch.object(module.time, "monotonic", side_effect=lambda: clock[0]):
            obs = module.Observations()
            obs._refresh(reader)
        self.assertEqual(obs.next_at[reader.graph.scope.workspace], clock[0] + 150)

    def test_schedule_coalesces_until_the_running_attempt_finishes(self):
        from agentos.storage.integrity_background import Observations

        entered, release = threading.Event(), threading.Event()

        def observe(observer):
            entered.set()
            release.wait(5)

        reader = self._reader(observe)
        obs = Observations()
        obs.schedule(reader)
        self.assertTrue(entered.wait(2))
        first = obs.thread
        obs.schedule(reader)
        self.assertIs(obs.thread, first)
        self.assertEqual(reader.observe.call_count, 1)
        release.set()
        first.join(5)
        self.assertFalse(first.is_alive())

    def test_future_next_at_does_not_start_another_attempt(self):
        from agentos.storage.integrity_background import Observations

        reader = self._reader()
        obs = Observations()
        obs.next_at[reader.graph.scope.workspace] = time.monotonic() + 60
        obs.schedule(reader)
        reader.observe.assert_not_called()
        self.assertTrue(obs.thread is None or not obs.thread.is_alive())

    def test_close_cancels_the_owned_connection_and_stops_scheduling(self):
        from agentos.storage.integrity_background import Observations

        entered, release = threading.Event(), threading.Event()
        conn = mock.Mock()
        conn.cancel_safe.side_effect = lambda timeout=1: release.set()
        def observe(observer):
            observer.acquired(conn)
            entered.set()
            release.wait(5)
            observer.released()
        reader = self._reader(observe)
        obs = Observations()
        obs.schedule(reader)
        self.assertTrue(entered.wait(2))
        self.assertIs(obs.connection, conn)
        obs.close()
        conn.cancel_safe.assert_called()
        self.assertTrue(obs.closed)
        self.assertIsNone(obs.connection)
        self.assertEqual(obs._resume, {})
        later = self._reader()
        obs.schedule(later)
        later.observe.assert_not_called()

    def test_held_cursor_coordination_rejects_timeout_failure_and_late_read(self):
        from agentos.storage.integrity_background import (
            check_held_cursor_read, check_observation_worker,
        )

        check_held_cursor_read(True, None)
        check_observation_worker(True, False)
        with self.assertRaisesRegex(AssertionError, "observation worker timed out"):
            check_observation_worker(None, True)
        with self.assertRaisesRegex(AssertionError, "observation worker failed"):
            check_observation_worker(RuntimeError("scan failed"), False)
        with self.assertRaisesRegex(AssertionError, "observation worker did not complete"):
            check_observation_worker(None, False)
        with self.assertRaisesRegex(AssertionError, "observation worker failed"):
            check_held_cursor_read(True, RuntimeError("scan failed"))
        with self.assertRaisesRegex(AssertionError, "interactive read completed after cursor release"):
            check_held_cursor_read(False, None)
        with self.assertRaisesRegex(AssertionError, "observation worker finished before cursor release"):
            check_held_cursor_read(True, True)


class ObservationSelectionTest(unittest.TestCase):
    def test_new_reader_extends_retained_state_and_detects_invalid_appends(self):
        from agentos.storage.integrity_background import Observations

        obs = Observations()
        conn = _SnapshotConn()
        first, database, scope, project = _integrity_reader(obs, conn)
        state = {"scan": object()}
        with mock.patch("agentos.storage.integrity.verify", return_value=(_raw_proof(), state)) as verify, \
                mock.patch("agentos.storage.integrity.extend") as extend:
            first.observe(obs)
            self.assertEqual(verify.call_count, 1)
            extend.assert_not_called()
            conn.token = (1, 2, 0)
            extend.return_value = (_raw_proof(checked=2), {"scan": object()})
            second, _, _, _ = _integrity_reader(obs, conn, scope=scope, project=project, database=database)
            second.observe(obs)
            self.assertEqual(verify.call_count, 1)
            extend.assert_called_once()
            seen = obs.observed(scope.workspace, conn.token)
            self.assertTrue(seen["healthy"] and seen["available"] and not seen["stale"])
            self.assertEqual(seen["verified_token"], (1, 2, 0))
            self.assertEqual(seen["payload_chain"]["checked_count"], 2)
            extend.return_value = (_raw_proof(healthy=False, checked=3), {"scan": object()})
            conn.token = (1, 3, 0)
            second.observe(obs)
            broken = obs.observed(scope.workspace, conn.token)
            self.assertFalse(broken["healthy"])
            self.assertTrue(broken["available"])
            conn.token = (1, 4, 0)
            second.observe(obs)
            self.assertEqual(verify.call_count, 1)
            self.assertEqual(extend.call_count, 2)

    def test_unchanged_token_skips_the_walk_until_the_hourly_window(self):
        from agentos.storage.integrity_background import Observations

        obs = Observations()
        conn = _SnapshotConn()
        reader, database, scope, project = _integrity_reader(obs, conn)
        identity = (database.cache_identity, scope, project)
        with mock.patch("agentos.storage.integrity.verify", return_value=(_raw_proof(), {"scan": object()})) as verify, \
                mock.patch("agentos.storage.integrity.extend") as extend:
            reader.observe(obs)
            reader.observe(obs)
            self.assertEqual(verify.call_count, 1)
            extend.assert_not_called()
            obs._resume[identity]["full_at"] = time.monotonic() - 3600
            reader.observe(obs)
            self.assertEqual(verify.call_count, 2)

    def test_failed_or_unusable_resume_does_not_full_scan_inside_the_hour(self):
        from agentos.storage.integrity_background import Observations

        obs = Observations()
        conn = _SnapshotConn()
        reader, database, scope, project = _integrity_reader(obs, conn)
        with mock.patch("agentos.storage.integrity.verify", side_effect=RuntimeError("scan failed")) as verify, \
                mock.patch("agentos.storage.integrity.extend") as extend:
            obs._refresh(reader)
            conn.token = (1, 2, 0)
            obs.next_at.clear()
            obs._refresh(reader)
            self.assertEqual(verify.call_count, 1)
            extend.assert_not_called()
            pending = obs.observed(scope.workspace, conn.token)
            self.assertFalse(pending["available"])
            self.assertTrue(pending["stale"])

    def test_explicit_full_verification_ignores_the_hourly_hold(self):
        from agentos.storage.integrity_background import Observations

        obs = Observations()
        conn = _SnapshotConn()
        reader, database, scope, project = _integrity_reader(obs, conn)
        identity = (database.cache_identity, scope, project)
        with mock.patch("agentos.storage.integrity.verify", return_value=(_raw_proof(), {"scan": object()})) as verify, \
                mock.patch("agentos.storage.integrity.extend") as extend:
            reader.observe(obs)
            obs.next_at[scope.workspace] = time.monotonic() + 60
            reader.read(refresh=True)
            self.assertEqual(verify.call_count, 2)
            extend.assert_not_called()
            self.assertGreater(obs.next_at[scope.workspace], time.monotonic())
            self.assertEqual(obs.plan(identity, conn.token)[0], "skip")

    def test_resume_cannot_cross_database_or_authorization_identities(self):
        from agentos.storage.database import Scope
        from agentos.storage.integrity_background import Observations

        obs = Observations()
        workspace, principal, project = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        token, later = (1, 1, 0), (1, 2, 0)
        now = time.monotonic()
        home = ("db", Scope(workspace, principal), project)
        obs._resume[home] = {"full_at": now, "token": token, "healthy": True, "state": object(),
                             "workspace": workspace}
        self.assertEqual(obs.plan(home, later)[0], "extend")
        self.assertEqual(obs.plan(("other-db", Scope(workspace, principal), project), later)[0], "verify")
        self.assertEqual(obs.plan(("db", Scope(workspace, uuid.uuid4()), project), later)[0], "verify")
        self.assertEqual(obs.plan(("db", Scope(workspace, principal), uuid.uuid4()), later)[0], "verify")

    def test_evicted_observation_drops_resume_and_fence_failure_does_not_publish(self):
        from agentos.storage.database import StorageError
        from agentos.storage.integrity_background import Observations

        obs = Observations()
        conn = _SnapshotConn()
        reader, database, scope, project = _integrity_reader(obs, conn)
        identity = (database.cache_identity, scope, project)
        with mock.patch("agentos.storage.integrity.verify", return_value=(_raw_proof(), {"scan": object()})):
            reader.observe(obs)
        self.assertIn(identity, obs._resume)
        for index in range(32):
            obs.publish(uuid.uuid4(), {"verified_token": (index, 0, 0), "healthy": True})
        self.assertNotIn(scope.workspace, obs.reports)
        self.assertNotIn(identity, obs._resume)
        phases = []

        @contextmanager
        def fenced(scope):
            phases.append("enter")
            yield conn
            phases.append("exit")
            raise StorageError("claim lost")

        database.read_snapshot = fenced
        with mock.patch("agentos.storage.integrity.verify", return_value=(_raw_proof(), {"scan": object()})):
            with self.assertRaises(StorageError):
                reader.observe(obs)
        self.assertEqual(phases, ["enter", "exit"])
        self.assertNotIn(scope.workspace, obs.reports)

    def test_explicit_corruption_invalidates_retained_healthy_observation(self):
        from agentos.storage.integrity_background import Observations

        obs = Observations()
        conn = _SnapshotConn()
        reader, database, scope, project = _integrity_reader(obs, conn)
        identity = (database.cache_identity, scope, project)
        with mock.patch("agentos.storage.integrity.verify", return_value=(_raw_proof(), {"scan": object()})) as verify, \
                mock.patch("agentos.storage.integrity.extend") as extend:
            reader.observe(obs)
            self.assertEqual(obs.plan(identity, (1, 2, 0))[0], "extend")
            verify.return_value = (_raw_proof(healthy=False), {"scan": object()})
            self.assertFalse(reader.read(refresh=True)["healthy"])
            self.assertFalse(obs.observed(scope.workspace, conn.token)["healthy"])
            self.assertEqual(obs.plan(identity, (1, 2, 0))[0], "hold")
            conn.token = (1, 2, 0)
            extend.return_value = (_raw_proof(checked=2), {"scan": object()})
            reader.observe(obs)
            extend.assert_not_called()
            self.assertFalse(obs.observed(scope.workspace, conn.token)["healthy"])

    def test_in_flight_extend_cannot_restore_invalidated_healthy_proof(self):
        from agentos.storage.integrity_background import Observations

        obs = Observations()
        conn = _SnapshotConn()
        reader, database, scope, project = _integrity_reader(obs, conn)
        identity = (database.cache_identity, scope, project)
        started, release = threading.Event(), threading.Event()
        worker = threading.Thread(target=reader.observe, args=(obs,))
        with mock.patch("agentos.storage.integrity.verify", return_value=(_raw_proof(), {"scan": object()})) as verify, \
                mock.patch("agentos.storage.integrity.extend") as extend:
            reader.observe(obs)
            conn.token = (1, 2, 0)

            def slow_extend(conn, workspace, resume):
                started.set()
                self.assertTrue(release.wait(2))
                return _raw_proof(checked=2), {"scan": object()}

            extend.side_effect = slow_extend
            try:
                worker.start()
                self.assertTrue(started.wait(2))
                verify.return_value = (_raw_proof(healthy=False), {"scan": object()})
                self.assertFalse(reader.read(refresh=True)["healthy"])
                self.assertFalse(obs.observed(scope.workspace, conn.token)["healthy"])
            finally:
                release.set()
                if worker.ident is not None:
                    worker.join(2)
            self.assertFalse(worker.is_alive())
            self.assertFalse(obs.observed(scope.workspace, conn.token)["healthy"])
            self.assertEqual(obs.plan(identity, (1, 3, 0))[0], "hold")

    def test_observe_inside_writer_transaction_does_not_publish_uncommitted_state(self):
        from agentos.storage.integrity_background import Observations

        obs = Observations()
        conn = _SnapshotConn()
        reader, database, scope, project = _integrity_reader(obs, conn)
        identity = (database.cache_identity, scope, project)
        with mock.patch("agentos.storage.integrity.verify", return_value=(_raw_proof(), {"scan": object()})) as verify, \
                mock.patch("agentos.storage.integrity.extend") as extend:
            reader.observe(obs)
            seeded = obs.reports[scope.workspace]
            resume = obs._resume[identity]
            state = resume.get("state")
            database.transaction_active = True
            reader.observe(obs)
            conn.token = (1, 99, 0)
            reader.observe(obs)
            self.assertIs(obs.reports[scope.workspace], seeded)
            self.assertIs(obs._resume[identity], resume)
            self.assertIs(resume.get("state"), state)
            database.transaction_active = False
            conn.token = (1, 1, 0)
            seen = obs.observed(scope.workspace, conn.token)
            self.assertTrue(seen["healthy"])
            self.assertEqual(seen["verified_token"], (1, 1, 0))
            verify.assert_called_once()
            extend.assert_not_called()


class DoctorSqliteReportTest(unittest.TestCase):
    """Doctor proofs beside a retired SQLite graph: the graph-less report
    reads the state root and operational.db, never graph.sqlite3."""

    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        # A leftover graph file in the state root, as an archived install has.
        with closing(sqlite3.connect(self.root / "graph.sqlite3")) as conn:
            conn.executescript(_DDL)
        self.now = time.time()

    def test_deep_recovery_inventory_has_owners_for_both_backends(self):
        from agentos.storage.host_inventory import reconcile
        root = self.root
        with mock.patch.dict(os.environ, {'AGENTOS_STATE_ROOT': str(root)}):
            sqlite_report = diagnose()['recovery_inventory']
        self.assertEqual(sqlite_report['state_root'], str(root))
        self.assertGreaterEqual(len(sqlite_report['categories']), 10)
        self.assertTrue(all(row['capture_owner'] and row['restore_owner']
                            for row in sqlite_report['categories']))
        self.assertIsInstance(sqlite_report['unknown_entries'], list)
        native_graph = SimpleNamespace(database=object(), state_root=root,
                                       verify_integrity=lambda: {})
        # Exercise the native deep route without a PostgreSQL service. Only
        # its database-dependent diagnostics are stubbed; reconciliation is real.
        with mock.patch('agentos.doctor.shallow_diagnose', return_value={'push_delivery': {}}), \
                mock.patch('agentos.storage.diagnostics.operational', return_value={}), \
                mock.patch('agentos.usage.lifetime_usage', return_value={}), \
                mock.patch('agentos.usage.burn_report', return_value={}), \
                mock.patch('agentos.storage.backup_diagnostics.report', return_value={}):
            native_report = diagnose(native_graph)['recovery_inventory']
        self.assertEqual(native_report, reconcile(root))
        self.assertEqual(native_report['categories'], sqlite_report['categories'])
        with mock.patch('agentos.storage.diagnostics.shallow', return_value={'push_delivery': {}}), \
                mock.patch('agentos.storage.db_cost.top_statements', return_value=[]), \
                mock.patch('agentos.storage.host_inventory.reconcile', side_effect=AssertionError('deep scan')):
            self.assertNotIn('recovery_inventory', shallow_diagnose(native_graph, root=root))

    def _offline_report(self) -> dict:
        with mock.patch.dict(os.environ, {"AGENTOS_STATE_ROOT": str(self.root)}):
            return diagnose()

    def test_offline_doctor_surfaces_latest_push_failure(self) -> None:
        operational = sqlite3.connect(self.root / "operational.db")
        try:
            operational.executescript("""
                CREATE TABLE push_devices (
                  token_fingerprint TEXT PRIMARY KEY,
                  environment TEXT NOT NULL
                );
                CREATE TABLE push_send_state (
                  channel TEXT PRIMARY KEY,
                  summary TEXT NOT NULL,
                  recorded_at TEXT NOT NULL
                );
            """)
            operational.execute(
                "INSERT INTO push_devices VALUES ('fingerprint','sandbox')")
            operational.execute(
                "INSERT INTO push_send_state VALUES (?,?,?)", (
                    "apns",
                    json.dumps({
                        "attempted": 1, "succeeded": 0, "failed": 1,
                        "ok": False,
                        "failures": [{
                            "status": 429,
                            "reason": "TooManyProviderTokenUpdates",
                        }],
                    }),
                    "2026-08-09T12:00:00+00:00",
                ))
            operational.commit()
        finally:
            operational.close()

        with mock.patch("agentos.doctor.time.time", return_value=self.now):
            report = self._offline_report()

        self.assertEqual(report["apns"]["registered_device_count"], 1)
        self.assertEqual(report["apns"]["environment"], "sandbox")
        self.assertEqual(report["apns"]["last_send"]["recorded_at"],
                         "2026-08-09T12:00:00+00:00")
        self.assertFalse(report["apns"]["last_send"]["ok"])
        self.assertEqual(
            report["apns"]["last_send"]["failures"][0]["reason"],
            "TooManyProviderTokenUpdates")
        with (
            mock.patch("agentos.doctor.time.time", return_value=self.now),
            mock.patch("agentos.doctor.read_push_health",
                       return_value={"registered_device_count": 0,
                                     "environment": "none",
                                     "last_send": None}),
        ):
            without_delivery = self._offline_report()
        self.assertEqual(
            {key: value for key, value in report.items() if key != "apns"},
            {key: value for key, value in without_delivery.items()
             if key != "apns"},
        )

    def test_offline_push_delivery_is_truthful_when_empty(self) -> None:
        report = self._offline_report()
        self.assertEqual(report["apns"]["registered_device_count"], 0)
        self.assertIsNone(report["apns"]["last_send"])
        self.assertFalse((self.root / "operational.db").exists())


class DoctorChainIntegrityTest(SnapshotCase):
    """The chain report must certify all three verify_integrity() dimensions,
    not the payload chain alone."""

    @staticmethod
    def _chain(graph: Graph) -> dict:
        return _chain_from_integrity(graph.verify_integrity())

    def test_healthy_graph_reports_healthy_chain(self) -> None:
        self.graph.put_node("Idea", {"n": 1}, PROV)
        report = self._chain(self.snapshot())
        self.assertTrue(report["healthy"])
        self.assertIsNone(report["first_break"])
        self.assertEqual(report["checked_count"], 1)
        self.assertEqual(report["grandfathered_count"], 0)

    def test_envelope_only_corruption_is_reported_unhealthy(self) -> None:
        node = self.graph.put_node("Idea", {"n": 1}, PROV)
        snapshot = self.snapshot(_sql("UPDATE nodes SET type='Mission' WHERE id=?", (node.id,)))
        self.assertTrue(snapshot.verify_integrity()["payload_chain"]["healthy"])
        report = self._chain(snapshot)
        self.assertFalse(report["healthy"])
        self.assertEqual(report["first_break"]["dimension"], "envelope_chain")

    def test_asserted_edge_only_corruption_is_reported_unhealthy(self) -> None:
        a = self.graph.put_node("Idea", {"n": 1}, PROV)
        b = self.graph.put_node("Mission", {"n": 2}, PROV)
        self.graph.put_edge(a.id, b.id, "proposes", kind="asserted")
        snapshot = self.snapshot(_sql(
            "INSERT INTO edges(src, dst, type, kind, created_at) VALUES(?,?,?,?,?)",
            (b.id, a.id, "proposes", "asserted", "2026-01-01T00:00:00.000Z")))
        self.assertTrue(snapshot.verify_integrity()["payload_chain"]["healthy"])
        report = self._chain(snapshot)
        self.assertFalse(report["healthy"])
        self.assertEqual(report["first_break"]["dimension"], "edge_chain")

    def test_schema_v1_grandfathered_rows_still_verify_healthy(self) -> None:
        self.graph.put_node("Mission", {"new": True}, PROV)
        report = self._chain(self.snapshot(_legacy_prefix))
        self.assertTrue(report["healthy"])
        self.assertIsNone(report["first_break"])
        self.assertEqual(report["grandfathered_count"], 1)
        self.assertEqual(report["checked_count"], 1)

    def test_chain_report_calls_verify_integrity_exactly_once(self) -> None:
        self.graph.put_node("Idea", {"n": 1}, PROV)
        snapshot = self.snapshot()
        with mock.patch.object(
                snapshot, "verify_integrity",
                wraps=snapshot.verify_integrity) as verify:
            report = self._chain(snapshot)
        self.assertEqual(verify.call_count, 1)
        self.assertTrue(report["healthy"])


if __name__ == "__main__":
    unittest.main()
