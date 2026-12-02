#!/usr/bin/env python3
"""Disposable logical-backup restore and stale-worker proof. Not PITR qualification."""

import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agentos.storage.blobs import BlobStore
from agentos.storage.database import Database, Scope, StorageError
from agentos.storage.identity import IdentityAdmin
from agentos.storage.jobs import JobStore
from agentos.storage.job_recoveries import JobRecoveries
from agentos.storage import recovery
from agentos.storage.graph import GraphStore
from agentos.idempotency import RequestIdempotency
from agentos.storage.replay import RequestReplay
from agentos.storage.replay_import import import_replay
from agentos.storage.schema import install
from tools.postgres_rehearsal import disposable_postgres
from tools.postgres_core_proof import rejected


def prove(binaries):
    import psycopg
    from psycopg.conninfo import make_conninfo

    with TemporaryDirectory(prefix="aos-recovery-") as directory, disposable_postgres(binaries) as source_dsn:
        root = Path(directory)
        original = BlobStore(root / "source-bodies")
        restored = BlobStore(root / "restored-bodies")
        with psycopg.connect(source_dsn, autocommit=True) as admin:
            admin.execute("CREATE ROLE aos_runtime LOGIN NOSUPERUSER NOBYPASSRLS")
            install(admin, runtime_role="aos_runtime")
            catalog = IdentityAdmin(admin)
            workspace = catalog.workspace("restore-proof")
            person = catalog.person(workspace, "fixture")
            principal = catalog.principal(workspace, person, provider="legacy-agent-api", subject="fixture")
            project = catalog.project(workspace, "fixture")
            catalog.membership(workspace, project, principal, "owner")
            other_project = catalog.project(workspace, "other fixture")
            catalog.membership(workspace, other_project, principal, "owner")
            scope = Scope(workspace, principal)
            replay_path = root / "replay.sqlite3"
            old_replay = RequestIdempotency(replay_path)
            old_replay.begin("fixture", "finished", "/fixture", "digest")
            old_replay.complete("fixture", "finished", "/fixture", "digest", 201, '{ "exact": true }')
            import_replay(admin, workspace, replay_path, {"fixture": principal})
            source = Database(make_conninfo(source_dsn, user="aos_runtime"))
            try:
                replay = RequestReplay(source, lambda actor: source.resolve_verified_identity(
                    workspace, provider="legacy-agent-api", subject=actor))
                assert replay.begin("fixture", "incomplete", "/fixture", "digest").action == "execute"
                with source.transaction(scope) as conn:
                    graph = GraphStore(conn, scope, project)
                    mission = graph.put_node("Mission", {"goal": "preserve historical bytes"}, {"creator": "fixture"})
                    event = graph.put_node("Event", {"kind": "fixture"}, {"creator": "fixture"})
                    graph.put_edge(mission.id, event.id, "produced")
                    conversation = graph.put_node("Conversation", {"turn": 1}, {"creator": "fixture"})
                    revision = graph.put_node("Conversation", {"turn": 2}, {"creator": "fixture"})
                    graph.put_edge(revision.id, conversation.id, "supersedes")
                with source.transaction(scope) as conn:
                    graph = GraphStore(conn, scope, project)
                    assert graph.require(mission.id).digest == mission.digest
                    assert [(edge.type, node.id) for edge, node in graph.neighbors(mission.id)] == [("produced", event.id)]
                    graph.put_node("Event", {"kind": "after-seed"}, {"creator": "fixture"})
                jobs = JobStore(source, original)
                jobs.accept(scope, project, job_id="in-flight", kind="fixture", request={"prompt": "preserve me"})
                worker = jobs.claim(scope, project, "in-flight", expected_version=0)
                assert JobRecoveries(source, original).reserve(scope, project, "in-flight", worker["token"],
                    retry_class="fixture", trigger={"prompt": "preserve me"}, key="first")
                reference = jobs.get(scope, project, "in-flight")["request_ref"]
                before = recovery.verify(admin, workspace, original)
            finally:
                source.close()
        backup = root / "database.dump"
        subprocess.run([str(binaries / "pg_dump"), "--dbname", source_dsn,
                        "--format=custom", "--file", str(backup)], check=True, capture_output=True, timeout=30)
        backup.chmod(0o600)
        assert restored.put(original.read(reference)) == reference
        with disposable_postgres(binaries) as restored_dsn, psycopg.connect(restored_dsn, autocommit=True) as admin:
            admin.execute("CREATE ROLE aos_runtime LOGIN NOSUPERUSER NOBYPASSRLS")
            subprocess.run([str(binaries / "pg_restore"), "--dbname", restored_dsn,
                            "--exit-on-error", str(backup)], check=True, capture_output=True, timeout=30)
            after = recovery.verify(admin, workspace, restored)
            assert before == after and after["healthy"]
            empty = BlobStore(root / "missing-bodies")
            rejected(StorageError, lambda: recovery.verify(admin, workspace, empty))
            runtime = Database(make_conninfo(restored_dsn, user="aos_runtime"))
            try:
                replay = RequestReplay(runtime, lambda actor: runtime.resolve_verified_identity(
                    workspace, provider="legacy-agent-api", subject=actor))
                assert replay.begin("fixture", "finished", "/fixture", "digest").response_json == '{ "exact": true }'
                assert replay.begin("fixture", "incomplete", "/fixture", "digest").action == "ambiguous"
                with runtime.transaction(scope) as conn:
                    graph = GraphStore(conn, scope, project)
                    assert graph.require(mission.id).digest == mission.digest
                    assert [(edge.type, node.id) for edge, node in graph.neighbors(mission.id)] == [("produced", event.id)]
                jobs = JobStore(runtime, restored)
                fenced = recovery.fence_project(runtime, scope, project, reason="disposable restore proof")
                assert fenced["jobs"] == 1 and not fenced["external_outcomes_reconciled"]
                rejected(StorageError, lambda: jobs.finish(scope, project, "in-flight", worker["token"], result={"late": True}))
                version = jobs.get(scope, project, "in-flight")["version"]
                rejected(StorageError, lambda: jobs.retry(scope, project, "in-flight", expected_version=version, reason="unsafe"))
                jobs.retry(scope, project, "in-flight", expected_version=version, reason="fixture has no external effects",
                           reconciliation={"safe_to_retry": True, "evidence": "disposable test; no provider dispatched"})
                assert jobs.get(scope, project, "in-flight")["current_attempt"] == 2
                selected = jobs.claim(scope, project, "in-flight", expected_version=version + 1)
                assert not JobRecoveries(runtime, restored).reserve(scope, project, "in-flight", selected["token"],
                    retry_class="fixture", trigger={"prompt": "preserve me"}, key="after-restore")
                assert recovery.verify(admin, workspace, restored)["healthy"]
            finally:
                runtime.close()
        return {"schema": "agentos.storage-recovery-proof.v1", "logical_restore_equal": True,
                "missing_artifact_refused": True, "restored_worker_fenced": True,
                "uncertain_retry_requires_reconciliation": True,
                "replay_ledger_restored_without_reexecution": True,
                "consumed_recovery_budget_survives_restore_and_retry": True,
                "backup_sha256": hashlib.sha256(backup.read_bytes()).hexdigest(),
                "production_connected": False, "off_host_backup_qualified": False, "pitr_qualified": False}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--postgres-bin", type=Path, required=True)
    print(json.dumps(prove(parser.parse_args().postgres_bin), indent=2))
