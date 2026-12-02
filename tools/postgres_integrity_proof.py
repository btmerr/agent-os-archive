#!/usr/bin/env python3
"""Scoped graph-integrity proof using a private PostgreSQL cluster."""

import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agentos.storage.database import Database, Scope
from agentos.storage.identity import IdentityAdmin
from agentos.storage.project_graph import ProjectGraph
from agentos.graph import GraphError
from tools.postgres_core_proof import rejected
from tools.postgres_rehearsal import native_fixture, scoped_identity, proof_cli


def exercise_planner(graph):
    from agentos import policy
    from agentos.oracle.planner import Planner
    from tests.test_planner_graph_integrity import mission_payload

    with TemporaryDirectory(prefix="aos-native-proposal-") as root:
        conversation = graph.put_node("Conversation", {"turns": [], "engine": "codex",
            "repository": {"root": root, "base_branch": "main", "base_commit": "abc123", "slug": None},
            "available_execution_engines": ["codex"]}, {"creator": "fixture"})
        planner = Planner(graph, {}, {"codex"})
        for fast_path in (False, True):
            with patch.object(policy, "fast_path_enabled", return_value=fast_path):
                view = planner._advance(conversation, {"kind": "proposal", "text": "Ready", "mission": mission_payload()}, idea=None)
            assert view["state"] == "SPEC_READY"
            evidence = graph.require(view["decision_id"]).payload["evidence_pack"]
            assert evidence["evidence_claim"]["chain_healthy"]
            assert evidence["blast_radius"]["evidence_claim"]["chain_healthy"]


def exercise_impact_reads(graph, other):
    from agentos.oracle.planner import repository_impact_dossiers

    binding = {"repository_identity": "/fixture/repo", "base_commit": "base", "tree_digest": "tree"}
    payload = {"format": "agentos-impact-dossier", "format_version": 1, "binding": binding}
    exact = graph.put_node("Evidence", payload, {"creator": "fixture"})
    stale = graph.put_node("Evidence", {**payload, "binding": {**binding, "base_commit": "older"}}, {"creator": "fixture"})
    other.put_node("Evidence", payload, {"creator": "fixture"})
    found = repository_impact_dossiers(graph, {"root": "/fixture/repo", "base_commit": "base", "tree_digest": "tree"})
    assert [item["evidence_id"] for item in found["matching"]] == [exact.id]
    assert [item["evidence_id"] for item in found["stale"]] == [stale.id]
    assert len(graph.impact_dossier_nodes("/fixture/repo", limit=1)) == 1
    with graph.transaction() as tx:
        for index in range(1001):
            tx.put_node("Evidence", {**payload, "binding": {**binding, "repository_identity": "/fixture/large"}, "ordinal": index}, {"creator": "fixture"})
    assert len(graph.impact_dossier_nodes("/fixture/repo", limit=100000)) == 2
    rejected(GraphError, lambda: graph.impact_dossier_nodes("/fixture/large", limit=100000))


def exercise_observer(graph, reading):
    from agentos.storage.graph import verify
    entered, release, expired = Event(), Event(), Event()
    observations = graph.database.integrity_observations

    def held(conn, workspace, **options):
        entered.set()
        if not release.wait(5):
            expired.set()
        return verify(conn, workspace, **options)

    with patch('agentos.storage.integrity.verify', side_effect=held):
        graph.schedule_integrity_observation()
        try:
            assert entered.wait(2)
            first = observations.thread
            observed = graph.integrity_observation()
            graph.schedule_integrity_observation()
            assert observations.thread is first and not expired.is_set()
            assert observed['available'] and observed['observation_only']
            assert not reading.integrity_observation()['available']
        finally:
            release.set()
            if observations.thread is not None:
                observations.thread.join(5)
        assert not observations.thread.is_alive()


def exercise(admin, database, scope, reader, project, private):
    import psycopg

    graph = ProjectGraph(database, scope, project)
    other = ProjectGraph(database, scope, private)
    reading = ProjectGraph(database, Scope(scope.workspace, reader), project)
    node = graph.put_node("Event", {"kind": "fixture"}, {"creator": "fixture"})
    secret = other.put_node("Event", {"kind": "private-marker-never-returned"}, {"creator": "fixture"})
    token = graph.mutation_token()
    with patch.object(database.integrity_observations, 'schedule'), patch(
            'agentos.storage.integrity.verify', side_effect=AssertionError('cold observation audited')):
        cold = graph.integrity_observation()
        assert not cold['available'] and cold['stale']
    report = graph.verify_integrity()
    assert report["healthy"] and report["available"] and not report["stale"]
    assert graph.mutation_token() == token
    assert secret.id not in json.dumps(report) and "private-marker" not in json.dumps(report)
    assert reading.verify_integrity() == {"healthy": False, "available": False, "scope": "workspace", "reason": "workspace_visibility_incomplete"}
    assert reading.get(secret.id) is None
    with patch("agentos.storage.integrity.verify", side_effect=AssertionError("cached proof rescanned")):
        assert graph.last_verified_integrity() == report
        graph.put_edge(node.id, node.id, "derived_from", kind="derived", method="fixture")
        assert graph.mutation_token() != token
        cached = graph.last_verified_chain()
        assert cached["stale"] and cached["verified_token"] == report["verified_token"]
    fresh = graph.verify_integrity()
    assert fresh["healthy"] and not fresh["stale"]
    # Interactive guarded reads: the proof at the current token comes from
    # the cache while nothing was appended, and from extending the cached
    # chain tails over only the appended rows once something was. Neither
    # re-hashes history.
    with patch("agentos.storage.integrity.verify", side_effect=AssertionError("current read rescanned history")):
        current = graph.current_integrity()
        assert current["healthy"] and not current["stale"] and current["verified_token"] == fresh["verified_token"]
        appended = graph.put_node("Event", {"kind": "fixture-appended"}, {"creator": "fixture"})
        graph.put_edge(node.id, appended.id, "produced")
        extended = graph.current_integrity()
        assert extended["healthy"] and not extended["stale"] and extended["verified_token"] != fresh["verified_token"]
        assert extended["payload_chain"]["checked_count"] == fresh["payload_chain"]["checked_count"] + 1
        assert extended["edge_chain"]["checked_count"] == fresh["edge_chain"]["checked_count"] + 1
        assert graph.last_verified_integrity()["verified_token"] == extended["verified_token"]
        # An appended row that was tampered before the extension is caught by the extension itself.
        tampered = graph.put_node("Event", {"kind": "fixture-tampered"}, {"creator": "fixture"})
        kept = admin.execute("SELECT payload FROM agentos.graph_nodes WHERE workspace_id=%s AND id=%s", (scope.workspace, tampered.id)).fetchone()[0]
        admin.execute("UPDATE agentos.graph_nodes SET payload=%s WHERE workspace_id=%s AND id=%s", (b'{"kind":"altered"}', scope.workspace, tampered.id))
        broken = graph.current_integrity()
        assert not broken["healthy"] and not broken["payload_chain"]["healthy"]
        admin.execute("UPDATE agentos.graph_nodes SET payload=%s WHERE workspace_id=%s AND id=%s", (kept, scope.workspace, tampered.id))
    # A broken cached proof never extends: the next current read is a full scan.
    assert graph.current_integrity()["healthy"] == graph.verify_integrity()["healthy"] == True
    exercise_observer(graph, reading)
    # Corrupt only the disposable fixture, then restore its exact bytes.
    original = admin.execute("SELECT payload FROM agentos.graph_nodes WHERE workspace_id=%s AND id=%s", (scope.workspace, secret.id)).fetchone()[0]
    try:
        admin.execute("UPDATE agentos.graph_nodes SET payload=%s WHERE workspace_id=%s AND id=%s", (b'{"kind":"altered"}', scope.workspace, secret.id))
        damaged = graph.verify_integrity()
        assert not damaged["healthy"] and not damaged["payload_chain"]["healthy"]
        assert secret.id not in json.dumps(damaged) and "private-marker" not in json.dumps(damaged)
    finally:
        admin.execute("UPDATE agentos.graph_nodes SET payload=%s WHERE workspace_id=%s AND id=%s", (original, scope.workspace, secret.id))
    assert graph.verify_integrity()["healthy"]
    exercise_planner(graph)
    exercise_impact_reads(graph, other)
    catalog = IdentityAdmin(admin)
    catalog.membership(scope.workspace, private, reader, "reader")
    assert reading.verify_integrity()["healthy"]
    catalog.remove_membership(scope.workspace, private, reader)
    assert not reading.last_verified_integrity()["available"]
    catalog.revoke(scope.workspace, reader)
    rejected(psycopg.errors.InsufficientPrivilege, reading.last_verified_integrity)
    rejected(psycopg.errors.InsufficientPrivilege, reading.mutation_token)
    rejected(psycopg.errors.InsufficientPrivilege, reading.integrity_observation)
    return {"complete_visibility_verifies_all_graph_dimensions": True, "partial_visibility_cannot_claim_integrity": True,
            "cold_and_concurrent_observations_never_wait_for_full_audit": True,
            "reports_exclude_cross_project_record_details": True, "cached_proofs_expose_staleness_without_rescanning": True,
            "membership_and_principal_revocation_rechecked": True, "derived_appends_invalidate_read_tokens": True,
            "real_planner_finalizes_proposals_with_native_integrity": True, "providers_invoked": False,
            "impact_reads_filter_before_bounding_and_refuse_oversized_history": True,
            "production_connected": False}


def prove(binaries):
    from psycopg.conninfo import make_conninfo

    with native_fixture(binaries) as (dsn, admin):
        scope, reader, project, private = scoped_identity(admin, "integrity proof")
        database = Database(make_conninfo(dsn, user="aos_runtime"))
        try:
            return exercise(admin, database, scope, reader, project, private)
        finally:
            database.close()


if __name__ == "__main__":
    proof_cli(prove, __doc__)
