"""Disposable native planning-schema recovery; fake planner only, no providers."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
import json
import sys
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentos.engine_health import record_planning_schema_event
from agentos.oracle.transport import OracleError
from agentos.service import MissionService
from agentos.storage import planning_probes as probes, recovery
from agentos.storage.blobs import BlobStore
from agentos.storage.database import Database, Scope, StorageError
from agentos.storage.identity import IdentityAdmin
from agentos.storage.jobs import JobStore
from agentos.storage.project_graph import ProjectGraph
from agentos.storage.service import PostgresServicePersistence
from tools.postgres_core_proof import rejected
from tools.postgres_rehearsal import native_fixture, scoped_identity, restored_native_fixture, proof_cli
from tools.postgres_worker_checks import exercise_worker

CAPABILITY = {"eligibility": {"selectable": True, "planning": False}}
NOW = 200000.0
DAY = 86400.0


@contextmanager
def service_fixture(database, scope, project, host, root, blobs):
    graph = ProjectGraph(database, scope, project)
    persistence = PostgresServicePersistence(graph, host=host, notification_channels=[], blobs=blobs)
    service = MissionService(graph, state_root=root, engines={}, oracle_transports={}, persistence=persistence)
    service.transports = {"codex": object()}
    service.engine_capabilities = Mock(return_value={"codex": CAPABILITY})
    try:
        yield persistence, service
    finally:
        service.notifier.close()


def failures(graph, engine="codex", at=100.0):
    for instant in (at, at + 1):
        record_planning_schema_event(graph, engine, passed=False, observed_at=instant)


def admit(persistence, service, now=NOW, engine="codex"):
    return probes.admit(persistence, service, engine, now, CAPABILITY)


def admission_cases(persistence, service, reader, private):
    import psycopg
    graph = service.graph
    failures(graph)
    assert admit(persistence, service, 1000) is None
    assert probes.admit(persistence, service, "codex", NOW, {}) is None
    rejected(ValueError, lambda: admit(persistence, service, float("nan")))
    with patch.object(JobStore, "claim_locked", side_effect=RuntimeError("fixture rollback")):
        rejected(RuntimeError, lambda: admit(persistence, service))
    with graph.database.transaction(graph.scope) as conn:
        assert conn.execute("SELECT count(*) AS n FROM job_current").fetchone()["n"] == 0
    with service_fixture(graph.database, Scope(graph.scope.workspace, reader), graph.project,
                         persistence.registry.host, service.state_root, persistence.blobs) as (read_p, reading):
        rejected(psycopg.errors.InsufficientPrivilege, lambda: admit(read_p, reading))
    denied = ProjectGraph(graph.database, Scope(graph.scope.workspace, reader), private)
    with patch.object(service, "graph", denied):
        rejected(psycopg.errors.InsufficientPrivilege, lambda: admit(persistence, service))


def scheduling_cases(persistence, service):
    callbacks = []
    class CapturedThread:
        def __init__(self, *, target, **kwargs):
            self.target = target
        def start(self):
            callbacks.append(self.target)
    # Use the real pool threads, patch only the scheduler's launch seam.
    with ThreadPoolExecutor(max_workers=3) as pool:
        with patch.object(probes, "Thread", CapturedThread):
            results = list(pool.map(lambda _: service._schedule_planning_schema_recovery(
                now=NOW, capabilities={"codex": CAPABILITY}), range(3)))
    assert sum(len(rows) for rows in results) == 1 and len(callbacks) == 1
    jobs = JobStore(service.graph.database, persistence.blobs)
    with service.graph.database.transaction(service.graph.scope) as conn:
        identity = conn.execute("SELECT id FROM job_current WHERE kind=%s", (probes.KIND,)).fetchone()["id"]
    assert jobs.get(service.graph.scope, service.graph.project, identity)["status"] == "running"
    def negative(bound, transports):
        def run(engine):
            record_planning_schema_event(bound, engine, passed=False, observed_at=NOW)
            raise OracleError("oracle.reply_schema_invalid")
        return Mock(probe_planning_schema=Mock(side_effect=run))
    with patch.object(probes, "Planner", side_effect=negative) as planner:
        callbacks[0]()
    assert planner.call_count == 1
    current = jobs.get(service.graph.scope, service.graph.project, identity)
    assert current["status"] == "done"
    assert persistence.blobs.read_json(current["result_ref"])["passed"] is False
    return identity


def outcome_cases(persistence, service):
    graph, blobs = service.graph, persistence.blobs
    jobs = JobStore(graph.database, blobs)
    assert admit(persistence, service, NOW + DAY - 1) is None
    identity, claim = admit(persistence, service, NOW + DAY)
    with patch.object(probes, "Planner", side_effect=RuntimeError("fixture response lost")):
        rejected(RuntimeError, lambda: probes.run(persistence, service, identity, claim))
    failed = jobs.get(graph.scope, graph.project, identity)
    assert failed["status"] == "error" and failed["attempts"][0]["error_code"] == "worker_outcome_unknown"
    assert admit(persistence, service, NOW + DAY * 10) is None
    success_case(persistence, service)
    failures(graph, "grok")
    service.transports["grok"] = object()
    service.engine_capabilities.return_value["grok"] = CAPABILITY
    identity, claim = admit(persistence, service, engine="grok")
    record_planning_schema_event(graph, "grok", passed=True, observed_at=NOW)
    with patch.object(probes, "Planner") as planner:
        assert probes.run(persistence, service, identity, claim)["skipped"]
    planner.assert_not_called()
    failures(graph, "kimi")
    identity, claim = admit(persistence, service, engine="kimi")
    recovery.fence_project(graph.database, graph.scope, graph.project, reason="fixture stopped workers")
    with patch.object(probes, "Planner") as planner:
        rejected(StorageError, lambda: probes.run(persistence, service, identity, claim))
    planner.assert_not_called()
    rejected(StorageError, lambda: admit(persistence, service, NOW + DAY * 10))


def success_case(persistence, service):
    graph = service.graph
    failures(graph, "claude")
    service.transports["claude"] = object()
    service.engine_capabilities.return_value["claude"] = CAPABILITY
    with patch.object(persistence, "blobs", None):
        rejected(StorageError, lambda: admit(persistence, service, engine="claude"))
    identity, claim = admit(persistence, service, engine="claude")
    def passed(bound, _transports):
        return Mock(probe_planning_schema=Mock(side_effect=lambda engine:
            record_planning_schema_event(bound, engine, passed=True, observed_at=NOW)))
    with patch.object(probes, "Planner", side_effect=passed) as planner:
        assert probes.run(persistence, service, identity, claim) == {"engine": "claude", "passed": True}
        rejected(StorageError, lambda: probes.run(persistence, service, identity, claim))
    assert planner.call_count == 1
    assert admit(persistence, service, NOW + DAY * 10, engine="claude") is None
    failures(graph, "hermes")
    service.transports["hermes"] = object()
    with patch.object(probes, "Thread", side_effect=RuntimeError("fixture thread could not start")):
        rejected(RuntimeError, lambda: service._schedule_planning_schema_recovery(
            now=NOW, capabilities={"hermes": CAPABILITY}))
    assert admit(persistence, service, NOW + DAY * 10, engine="hermes") is None


def references(admin, workspace):
    refs = []
    for (body,) in admin.execute("SELECT body FROM agentos.journal WHERE workspace_id=%s AND kind LIKE 'job.%%'", (workspace,)):
        payload = json.loads(bytes(body))["payload"]
        for row in (payload["job"], payload["attempt_row"]):
            refs.extend(row[key] for key in ("request_ref", "result_ref", "error_ref", "stream_ref") if row.get(key) is not None)
    return refs


def prove(binaries):
    from psycopg.conninfo import make_conninfo
    with TemporaryDirectory(prefix="aos-probe-") as directory, native_fixture(binaries) as (dsn, admin):
        root, blobs = Path(directory), BlobStore(Path(directory) / "bodies")
        scope, reader, project, private = scoped_identity(admin, "planning probe")
        host = IdentityAdmin(admin).host(scope.workspace, "fixture")
        database = Database(make_conninfo(dsn, user="aos_runtime"))
        try:
            with service_fixture(database, scope, project, host, root, blobs) as (persistence, service):
                admission_cases(persistence, service, reader, private)
                scheduling_cases(persistence, service)
                exercise_worker(service, root)
            with service_fixture(database, scope, project, host, root, blobs) as (persistence, service):
                outcome_cases(persistence, service)
            with restored_native_fixture(binaries, admin, scope.workspace, root, blobs, references(admin, scope.workspace)) as (restored, restored_blobs):
                restored_db = Database(make_conninfo(restored.info.dsn, user="aos_runtime"))
                try:
                    with service_fixture(restored_db, scope, project, host, root, restored_blobs) as (persistence, service):
                        with patch.object(probes, "Planner") as planner:
                            assert admit(persistence, service, NOW + DAY * 20) is None
                        planner.assert_not_called()
                finally:
                    restored_db.close()
            return {"atomic_admission_claim_and_concurrent_schedule": True, "reader_and_private_project_denied": True,
                    "durable_cooldown_known_negative_and_unknown_outcome": True, "changed_eligibility_and_recovery_fenced": True,
                    "existing_worker_renewal_and_evidence": True, "cold_restore_no_replay": True,
                    "real_provider_calls": False, "production_connected": False}
        finally:
            database.close()


if __name__ == "__main__":
    proof_cli(prove, __doc__)
