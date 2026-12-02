"""Native advisory persistence, stale observation denial and projection rebuild."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agentos.service import ServiceError
from agentos.storage.database import Database, StorageError
from agentos.storage.identity import IdentityAdmin
from agentos.storage.project_graph import ProjectGraph
from agentos.storage.workflow import WorkflowStore
from agentos.storage.mission_blockers import set_blocked, KIND
from agentos.storage.blobs import BlobStore
from agentos.storage import projections, recovery
from agentos.workflow import WorkflowCommand, ObservedEvent, WorkflowError
from tools.postgres_core_proof import rejected
from tools.postgres_rehearsal import native_fixture, scoped_identity, restored_native_fixture, proof_cli, mission_services


def exercise_blockers(admin, service, reading, other, root):
    import psycopg

    graph = service.graph
    store = WorkflowStore(graph.database)
    identity = "native-blocker-proof"
    store.create(graph.scope, graph.project, mission_id=identity, goal="retain advisory", key=identity)
    store.apply(graph.scope, graph.project, WorkflowCommand(identity, "APPROVED", "approve", expected_version=0), key="blocker-approve")
    run = graph.put_node("Run", {}, {"creator": "fixture", "mission": identity})
    graph.put_edge(identity, run.id, "executed_as")
    store.apply(graph.scope, graph.project, ObservedEvent(identity, "RUNNING", "launch", expected_version=1, run_id=run.id), key="blocker-launch")
    def update(value="fixture advisory", version=2, target=graph, observed_run=run.id):
        return set_blocked(target, identity, value, expected_version=version, run_id=observed_run)
    effects_before = admin.execute("SELECT * FROM agentos.effects WHERE mission_id=%s ORDER BY id", (identity,)).fetchall()
    with ThreadPoolExecutor(max_workers=2) as workers:
        assert all(workers.map(lambda _: update(), range(2)))
    assert len(graph.produced_events(identity, kind=KIND)) == 1
    current = service._mission_row(identity)
    assert current["state"] == "RUNNING" and current["workflow_version"] == 2
    assert current["blocked_reason"] == "fixture advisory"
    before = graph.mutation_token()
    assert update()
    rejected(psycopg.errors.InsufficientPrivilege, lambda: update(target=reading.graph))
    rejected(StorageError, lambda: update(target=other))
    rejected(WorkflowError, lambda: update("stale", version=1))
    assert not update("foreign Run", observed_run="not-the-current-run")
    with patch("agentos.storage.mission_blockers.append", side_effect=RuntimeError("fixture journal failure")):
        rejected(RuntimeError, lambda: update("interrupted"))
    assert graph.mutation_token() == before
    assert service._mission_row(identity)["blocked_reason"] == "fixture advisory"
    assert service._set_blocked(identity, None)
    assert service._mission_row(identity)["blocked_reason"] is None
    assert service._set_blocked(identity, "repeated advisory", run_id=run.id)
    assert admin.execute("SELECT * FROM agentos.effects WHERE mission_id=%s ORDER BY id", (identity,)).fetchall() == effects_before
    generation = projections.start(admin, graph.scope.workspace)
    while projections.catch_up(admin, graph.scope.workspace, generation, batch_size=3)["applied"]:
        pass
    projections.activate(admin, graph.scope.workspace, generation)
    visible = projections.portfolio(graph.database, graph.scope)
    row = next(row["body"] for row in visible["items"] if row["mission_id"] == identity)
    assert row["blocked_reason"] == "repeated advisory" and row["version"] == 2
    with admin.transaction():
        admin.execute("UPDATE agentos.projection_generations SET version=1 WHERE id=%s", (generation,))
        # Inspection uses this transaction to avoid reading an uncommitted change through another connection.
        rejected(StorageError, lambda: projections.catch_up(admin, graph.scope.workspace, generation))
        raise psycopg.Rollback()

    stdout = root / "blocker-stdout"
    stdout.write_text("")
    handle = SimpleNamespace(supervisor_pid=4242, paths=SimpleNamespace(stdout=stdout))
    sample = SimpleNamespace(wedged=True, window_deltas=[(0, 0)] * 20)
    with patch("agentos.service.executor_cpu_sample", return_value=(4242, 0)), \
            patch.object(service.registry, "sample_wedged_idle", return_value=sample), \
            patch.object(service.executor, "cancel", side_effect=AssertionError("advisory must not stop a process")):
        service._check_wedged_idle(identity, run, handle)
        assert "wedged-idle" in service._mission_row(identity)["blocked_reason"]
        assert service._mission_row(identity)["state"] == "RUNNING"
        decisions = [node for _, node in graph.neighbors(identity, edge_type="decides", direction="in") if node.type == "Decision"]
        assert len(decisions) == 1 and decisions[0].payload["kind"] == "wedged_idle"
        before_repeat = graph.mutation_token()
        service._check_wedged_idle(identity, run, handle)
        assert graph.mutation_token() == before_repeat
        rejected(psycopg.errors.InsufficientPrivilege,
                 lambda: reading.answer_decision(decision_id=decisions[0].id, choice="let_finish", approver="fixture"))
        response = service.answer_decision(decision_id=decisions[0].id, choice="let_finish", approver="fixture")
        assert response["choice"] == "let_finish"
        assert service._mission_row(identity)["blocked_reason"] is None
        assert service._mission_row(identity)["state"] == "RUNNING"
        rejected(ServiceError, lambda: service.answer_decision(decision_id=decisions[0].id, choice="let_finish", approver="fixture"))
    store.apply(graph.scope, graph.project, WorkflowCommand(identity, "CANCELLED", "cancel", expected_version=2), key="blocker-cancel")
    before = graph.mutation_token()
    assert not update("late observation")
    assert not service._set_blocked(identity, "late idle observation", run_id=run.id)
    assert graph.mutation_token() == before
    assert service._mission_row(identity)["blocked_reason"] is None
    shadow = projections.start(admin, graph.scope.workspace)
    while projections.catch_up(admin, graph.scope.workspace, shadow)["applied"]:
        pass
    projections.activate(admin, graph.scope.workspace, shadow)
    assert recovery.verify(admin, graph.scope.workspace, BlobStore(root / "bodies"))["healthy"]


def prove(binaries):
    from psycopg.conninfo import make_conninfo

    with TemporaryDirectory(prefix="aos-blockers-") as directory, native_fixture(binaries) as (dsn, admin):
        root = Path(directory)
        scope, reader, project, private = scoped_identity(admin, "mission blocker proof")
        host = IdentityAdmin(admin).host(scope.workspace, "fixture")
        database = Database(make_conninfo(dsn, user="aos_runtime"))
        try:
            with mission_services(database, scope, reader, project, host, root) as (owner, reading):
                exercise_blockers(admin, owner, reading, ProjectGraph(database, scope, private), root)
        finally:
            database.close()
        blobs = BlobStore(root / "bodies")
        with restored_native_fixture(binaries, admin, scope.workspace, root, blobs, []):
            pass
        assert not list(root.rglob("*.db"))
        return {"advisories_do_not_transition_or_dispatch": True, "scope_and_stale_run_denials": True,
                "duplicate_observation_no_write": True, "rollback_preserves_prior_blocker": True,
                "idle_advisory_keeps_run_running": True, "projection_rebuild_and_cold_restore": True,
                "public_let_finish_clears_advisory_without_stopping_run": True,
                "production_connected": False, "providers_invoked": False}


if __name__ == "__main__":
    proof_cli(prove, __doc__)
