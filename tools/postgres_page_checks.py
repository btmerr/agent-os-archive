"""Actual native mission collections, snapshot races and scoped closure reads."""

import json
from threading import Thread
from unittest.mock import patch

from agentos.mission_pages import MissionPageError
from agentos.storage.journal import append as journal_append
from agentos.storage.workflow import WorkflowStore
from agentos.workflow import WorkflowCommand, ObservedEvent
from agentos import policy
from tools.postgres_core_proof import rejected


def exercise_pages(service, reading, private):
    graph = service.graph
    store = WorkflowStore(graph.database)
    repository = "/fixture/native-pages"
    for identity, project, root in (("page-first", graph.project, repository),
                                    ("page-second", graph.project, repository),
                                    ("page-elsewhere", graph.project, "/fixture/elsewhere"),
                                    ("page-private", private.project, repository)):
        store.create(graph.scope, project, mission_id=identity, goal=identity, key=identity,
                     mission_payload={"goal": identity, "repository": {"root": root}, "engine": "fixture"})
    store.apply(graph.scope, graph.project, WorkflowCommand(mission_id="page-first", to_state="APPROVED",
                trigger="approve", expected_version=0), key="page-approve")
    before = graph.mutation_token()
    with patch.object(graph.database.integrity_observations, 'schedule'), patch.object(
            graph, 'verify_integrity', side_effect=AssertionError('summary performed a full audit')):
        observed = service.mission_summary_page(limit=1, repository_root=repository)
    assert {'available', 'stale', 'verified_at', 'verified_token'} <= set(observed['integrity'])
    first = reading.mission_summary_page(limit=1, repository_root=repository)
    second = reading.mission_summary_page(limit=1, repository_root=repository, cursor=first["pagination"]["next_cursor"])
    assert first["pagination"]["total"] == second["pagination"]["total"] == 2
    assert first["missions"][0]["mission_id"] != second["missions"][0]["mission_id"]
    assert second["pagination"]["next_cursor"] is None
    assert graph.mutation_token() == before
    assert "page-private" not in json.dumps([first, second])
    execution = service.mission_execution_page(limit=1, repository_root=repository)
    assert execution["integrity"]["chain_healthy"]
    assert execution["snapshot_token"] == service.mission_execution_page(limit=1, repository_root=repository)["snapshot_token"]
    scoped = reading.mission_execution_page(limit=1, repository_root=repository)
    assert not scoped["integrity"]["chain_healthy"] and "page-private" not in json.dumps(scoped)
    assert execution["snapshot_token"] != scoped["snapshot_token"]
    bad = service._encode_mission_cursor("not-a-timestamp", "page-first")
    rejected(MissionPageError, lambda: service.mission_execution_page(limit=1, cursor=bad))
    exercise_snapshot_race(service, execution, repository)
    run = graph.put_node("Run", {}, {"creator": "fixture", "mission": "page-first"})
    pull_request = graph.put_node("PullRequest", {}, {"creator": "fixture"})
    receipt = graph.put_node("Receipt", {"run": run.id, "effect": "pull_request_closed", "pull_request_state": "CLOSED", "merged": False}, {"creator": "fixture"})
    graph.put_edge(receipt.id, pull_request.id, "receipt_of")
    assert reading.graph.closed_without_merge_runs([run.id]) == set()
    graph.put_edge(run.id, pull_request.id, "delivered_as")
    assert reading.graph.closed_without_merge_runs([run.id]) == {run.id}
    graph.put_edge("page-first", run.id, "executed_as")
    store.apply(graph.scope, graph.project, ObservedEvent(mission_id="page-first", to_state="RUNNING",
                trigger="launch", run_id=run.id, expected_version=1), key="page-running")
    store.apply(graph.scope, graph.project, WorkflowCommand(mission_id="page-first", to_state="CANCELLED",
                trigger="cancel", expected_version=2), key="page-cancelled")
    summary = reading.mission_summary_page(limit=2, repository_root=repository, include_closed_without_merge=True)
    assert len(summary["missions"]) == 2
    assert next(row for row in summary["missions"] if row["mission_id"] == "page-first")["closed_without_merge"]
    configured = policy.get_int
    with patch.object(policy, "get_int", side_effect=lambda key: 1000 if key == "missions.page_max" else configured(key)):
        largest = reading.mission_summary_page(limit=1000, repository_root=repository)
    assert largest["pagination"]["limit"] == 1000 and largest["pagination"]["returned"] == 2


def exercise_snapshot_race(service, execution, repository):
    """An owner attached while a page is open never enters that page or its token."""
    graph = service.graph
    assert isinstance(execution["integrity"]["checked_count"], int) and execution["integrity"]["grandfathered_count"] == 0
    spare = graph.put_node("Run", {"allocation": {"worktree_path": "/fixture/spare"}}, {"creator": "fixture"})
    before_edge = service.mission_execution_page(limit=2, repository_root=repository)
    original = service._summary_pages._mission_execution_row
    calls = []
    def concurrent(row):
        calls.append(row["mission_id"])
        if len(calls) == 1:
            # Another connection attaches an owner while this page is open.
            writer = Thread(target=graph.put_edge, args=("page-second", spare.id, "executed_as"))
            writer.start()
            writer.join()
        return original(row)
    with patch.object(service._summary_pages, "_mission_execution_row", side_effect=concurrent):
        during = service.mission_execution_page(limit=2, repository_root=repository)
    after = service.mission_execution_page(limit=2, repository_root=repository)
    def runs(page):
        return next(row for row in page["missions"] if row["mission_id"] == "page-second")["runs"]
    # Rows, count and token all come from the snapshot opened before the edge
    # landed, so the page binds the ownership it shows, never a later one.
    assert len(calls) == 2 and runs(during) == [] and during["snapshot_token"] == before_edge["snapshot_token"]
    assert [run["run_id"] for run in runs(after)] == [spare.id] and after["snapshot_token"] != during["snapshot_token"]
    assert after["integrity"]["chain_healthy"] and after["integrity"]["checked_count"] > execution["integrity"]["checked_count"]
    moved = graph.mutation_token()
    with graph.database.transaction(graph.scope) as conn:
        # Unrelated journal traffic moves the workspace token, not the page's.
        journal_append(conn, graph.scope, graph.project, stream="fixture:noise", version=0, kind="fixture.noise", payload={})
    assert graph.mutation_token() != moved
    assert service.mission_execution_page(limit=2, repository_root=repository)["snapshot_token"] == after["snapshot_token"]
