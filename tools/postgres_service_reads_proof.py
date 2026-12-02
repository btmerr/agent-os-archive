#!/usr/bin/env python3
"""Run existing service read projections against disposable PostgreSQL."""

import argparse
from pathlib import Path
import sys
import json
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agentos.graph import GraphError
from agentos.mission_queries import MissionQueries
from agentos.projections import canonical_mission_rows
from agentos.storage.database import Database, Scope, StorageError
from agentos.storage.project_graph import ProjectGraph
from agentos.storage.workflow import WorkflowStore
from agentos.workflow import WorkflowCommand, ObservedEvent
from tools.postgres_core_proof import rejected
from tools.postgres_rehearsal import native_fixture, scoped_identity


def exercise_quota(admin, database, scope, reader, project, private):
    import psycopg
    from agentos.engine_health import classify_engine_quota, record_quota_event, hydrate_quota_cache, clear_quota_cache
    from agentos.storage.identity import IdentityAdmin

    graph = ProjectGraph(database, scope, project)
    other = ProjectGraph(database, scope, private)
    reading = ProjectGraph(database, Scope(scope.workspace, reader), project)
    record_quota_event(graph, classify_engine_quota("codex", succeeded=True, exit_code=0,
                                                   observed_at=300.0, source="execution"))
    record_quota_event(graph, classify_engine_quota("codex", succeeded=False, exit_code=1,
                        stderr_tail="quota exceeded", observed_at=200.0, source="execution"))
    record_quota_event(other, classify_engine_quota("codex", succeeded=False, exit_code=1,
                        stderr_tail="quota exceeded", observed_at=400.0, source="execution"))
    graph.put_node("Event", {"kind": "engine.quota", "state": "malformed"}, {"creator": "fixture"})
    graph.put_node("Event", {"kind": "not-quota"}, {"creator": "fixture"})
    assert len(list(graph.iter_events(kind="engine.quota", batch_size=2))) == 3
    clear_quota_cache(graph)
    assert hydrate_quota_cache(graph)["codex"]["observed_at"] == 300.0
    assert hydrate_quota_cache(other)["codex"]["observed_at"] == 400.0
    assert hydrate_quota_cache(reading)["codex"]["observed_at"] == 300.0
    run = graph.put_node("Run", {}, {"creator": "fixture"})
    event, _ = record_quota_event(graph, classify_engine_quota("codex", succeeded=True, exit_code=0,
                                        observed_at=500.0, source="execution"), run_id=run.id)
    assert graph.produced_events(run.id, kind="engine.quota")[0].id == event.id
    rejected(GraphError, lambda: record_quota_event(graph, classify_engine_quota(
        "codex", succeeded=True, exit_code=0, observed_at=600.0, source="execution"), run_id="absent"))
    clear_quota_cache(graph)
    assert hydrate_quota_cache(graph)["codex"]["observed_at"] == 500.0
    for target in (graph, other, reading):
        clear_quota_cache(target)
    assert hydrate_quota_cache(reading)["codex"]["observed_at"] == 500.0
    IdentityAdmin(admin).revoke(scope.workspace, reader)
    rejected(psycopg.errors.InsufficientPrivilege, lambda: hydrate_quota_cache(reading))
    return {"startup_quota_hydration_uses_scoped_event_batches": True,
            "quota_cache_isolated_by_project_and_principal": True,
            "revocation_denies_already_cached_quota": True,
            "quota_run_binding_is_atomic": True}


def check_imported_navigation(database, scope, projects, references, blobs):
    checked = 0
    for reference in references:
        archive = blobs.read_json(reference)
        if archive["schema"] != "agentos.legacy-workflow-row.v1":
            continue
        source = archive["mission"]
        graph = ProjectGraph(database, scope, projects[source["mission_id"]])
        current = canonical_mission_rows(graph, mission_id=source["mission_id"])[0]
        assert {field: current[field] for field in ("conversation_id", "decision_id")} == {
            field: source[field] for field in ("conversation_id", "decision_id")}
        assert current["workflow_version"] == archive["workflow"]["version"]
        checked += 1
    return checked


def exercise(admin, database, scope, reader, project, private):
    import psycopg

    graph = ProjectGraph(database, scope, project)
    other = ProjectGraph(database, scope, private)
    workflow = WorkflowStore(database)
    conversation = graph.put_node("Conversation", {"turns": []}, {"creator": "fixture"})
    decision = graph.put_node("Decision", {"kind": "approval"}, {"creator": "fixture"})
    foreign = other.put_node("Decision", {}, {"creator": "fixture"})
    rejected(GraphError, lambda: graph.put_edge(foreign.id, decision.id, "supersedes"))
    with graph.transaction() as tx:
        assert tx.get(foreign.id) is None
    for index in range(7):
        workflow.create(scope, project, mission_id=f"mission-{index}", goal=f"Fixture {index}", key=f"create-{index}",
                        mission_payload={"goal": f"Fixture {index}", "repository": {"root": "/fixture/repo"}},
                        conversation_id=conversation.id, decision_id=decision.id)
    workflow.create(scope, private, mission_id="private", goal="private", key="private",
                    mission_payload={"goal": "private", "repository": {"root": "/fixture/repo"}})
    rejected(StorageError, lambda: workflow.create(scope, project, mission_id="invalid-navigation", goal="invalid", key="invalid",
                                                    decision_id=foreign.id))
    assert graph.get("invalid-navigation") is None
    rejected(StorageError, lambda: workflow.create(scope, project, mission_id="invalid-type", goal="invalid", key="invalid-type",
                                                    decision_id=conversation.id))
    assert graph.get("invalid-type") is None
    assert {row['mission_id'] for row in canonical_mission_rows(graph)} == {f'mission-{index}' for index in range(7)}
    rejected(ValueError, lambda: graph.mission_rows())  # Low-level reads still require a page.
    rejected(ValueError, lambda: canonical_mission_rows(graph, limit=1001))
    rejected(ValueError, lambda: canonical_mission_rows(graph, limit=2, bound=("2026-09-09", "mission-1")))

    admin.execute("UPDATE agentos.missions SET updated_at='2026-09-09T00:00:00Z' WHERE project_id=%s", (project,))
    identities, bound = [], None
    while True:
        page = canonical_mission_rows(graph, limit=2, bound=bound, repository_root="/fixture/repo")
        if not page:
            break
        identities.extend(row["mission_id"] for row in page)
        assert all(row["conversation_id"] == conversation.id and row["decision_id"] == decision.id for row in page)
        bound = page[-1]["updated_at"], page[-1]["mission_id"]
    assert identities == [f"mission-{index}" for index in reversed(range(7))]
    assert canonical_mission_rows(graph, repository_root="/not-this-repo", limit=2) == []
    assert canonical_mission_rows(graph, mission_id="private", limit=1) == []
    from agentos.storage.repository_reads import known
    assert [row["root"] for row in known(graph)] == ["/fixture/repo"]
    reading = ProjectGraph(database, Scope(scope.workspace, reader), project)
    assert canonical_mission_rows(reading, limit=2)
    assert reading.get(foreign.id) is None
    rejected(GraphError, lambda: reading.neighbors(foreign.id))
    rejected(psycopg.errors.InsufficientPrivilege, lambda: canonical_mission_rows(
        ProjectGraph(database, Scope(scope.workspace, reader), private), limit=1))
    rejected(psycopg.errors.InsufficientPrivilege, lambda: reading.put_node("Event", {}, {"creator": "fixture"}))

    workflow.apply(scope, project, WorkflowCommand("mission-0", "APPROVED", "approve", expected_version=0), key="approve")
    row = canonical_mission_rows(graph, mission_id="mission-0")[0]
    assert row["state"] == "APPROVED" and row["workflow_version"] == 1
    assert [row["mission_id"] for row in canonical_mission_rows(graph, states=("APPROVED",), limit=2)] == ["mission-0"]
    answer = graph.put_node("Answer", {"choice": "approve", "approver": "Fixture owner"}, {"creator": "fixture"})
    graph.put_edge(answer.id, decision.id, "answers")
    run = graph.put_node("Run", {"engine": "fixture"}, {"creator": "fixture"})
    graph.put_edge("mission-0", run.id, "executed_as")
    workflow.apply(scope, project, ObservedEvent("mission-0", "RUNNING", "launch", expected_version=1, run_id=run.id), key="run")
    for node_type, payload, edge in (
        ("Evidence", {"passed": True, "observations": [{}]}, "produced"),
        ("Review", {"approve": True, "reviewer_engine": "fixture"}, "reviewed_by"),
        ("PullRequest", {"url": "https://example.test/pr/1", "is_draft": True}, "delivered_as"),
    ):
        node = graph.put_node(node_type, payload, {"creator": "fixture"})
        graph.put_edge(run.id, node.id, edge)
    receipt = graph.put_node("Receipt", {"run": run.id, "effect": "merge"}, {"creator": "fixture"})
    other.put_node("Receipt", {"run": run.id, "effect": "merge"}, {"creator": "fixture"})
    assert graph.latest_run_receipt(run.id, effect="merge").id == receipt.id
    queries = MissionQueries(graph)
    story = queries.mission_story(graph.require("mission-0"), canonical_mission_rows(graph, mission_id="mission-0")[0])
    assert len(story) == 6 and "Fixture owner" in story[1]["text"]
    assert "passed" in story[3]["text"] and "merged" in story[-1]["text"]
    subgraph = queries.subgraph("mission-0")
    assert not subgraph["truncated"] and answer.id in {node["id"] for node in subgraph["nodes"]}
    assert foreign.id not in {node["id"] for node in subgraph["nodes"]}
    from agentos.storage.journal import append
    def old_record(*args, **kwargs):
        kwargs["payload"] = {key: value for key, value in kwargs["payload"].items() if key != "navigation"}
        return append(*args, **kwargs)
    with patch("agentos.storage.workflow.append", side_effect=old_record):
        workflow.create(scope, project, mission_id="older-record", goal="older", key="older")
    rejected(StorageError, lambda: canonical_mission_rows(graph, mission_id="older-record", tolerate_missing=True))
    with graph.transaction() as tx:
        event = tx.put_node("Event", {"kind": "fixture.degree"}, {"creator": "fixture"})
        for _ in range(1001):
            tx.put_edge("mission-0", event.id, "produced")
    assert len(graph.produced_events("mission-0", kind="fixture.degree")) == 1001
    from agentos import policy
    original_limit = policy.get_int
    with patch.object(policy, 'get_int', side_effect=lambda key: 1000 if key == 'limits.graph_edges' else original_limit(key)):
        large = queries.subgraph('mission-0')
    assert large['truncated'] and len(large['edges']) == 1000
    assert event.id in {node['id'] for node in large['nodes']}
    return {"bounded_service_mission_reads": True, "tied_timestamp_paging": True,
            "exact_navigation_and_version": True, "scope_and_write_denials": True,
            "missing_legacy_navigation_refused_and_large_views_truthfully_truncated": True,
            "existing_mission_story_and_subgraph": True, "service_startup_migrated": False}


def prove(binaries):
    from psycopg.conninfo import make_conninfo
    with native_fixture(binaries) as (dsn, admin):
        scope, reader, project, private = scoped_identity(admin, "service reads")
        database = Database(make_conninfo(dsn, user="aos_runtime"))
        try:
            result = exercise(admin, database, scope, reader, project, private)
            result.update(exercise_quota(admin, database, scope, reader, project, private))
        finally:
            database.close()
    return {**result, "production_connected": False}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--postgres-bin", type=Path, required=True)
    print(json.dumps(prove(parser.parse_args().postgres_bin), indent=2))
