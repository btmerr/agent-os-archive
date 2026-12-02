#!/usr/bin/env python3
"""Prove atomic schema upgrades and administration without cluster-wide bypass."""

import argparse
from contextlib import ExitStack
import json
from pathlib import Path
import sys
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agentos.storage import schema
from agentos.storage.database import Database, StorageError
from agentos.storage.identity import IdentityAdmin
from tools.postgres_rehearsal import disposable_postgres
from tools.postgres_core_proof import rejected


def old_job(conn):
    """Version-4 row fixture; schema preservation only, not an artifact restore."""
    from psycopg.rows import dict_row
    from psycopg.types.json import Jsonb
    from agentos.storage.database import Scope
    from agentos.storage.journal import append

    identity = IdentityAdmin(conn)
    workspace = identity.workspace("version four job")
    person = identity.person(workspace, "fixture")
    principal = identity.principal(workspace, person, provider="fixture", subject="job")
    project = identity.project(workspace, "fixture")
    identity.membership(workspace, project, principal, "owner")
    reference = {"sha256": "0" * 64, "bytes": 17}
    with conn.transaction(), conn.cursor(row_factory=dict_row) as cursor:
        cursor.execute("SET LOCAL search_path TO agentos,pg_catalog")
        cursor.execute("SELECT set_config('agentos.workspace_id',%s,true),set_config('agentos.principal_id',%s,true)",
                       (str(workspace), str(principal)))
        for version, kind in enumerate(("job.accepted", "job.started", "job.finished")):
            position = append(cursor, Scope(workspace, principal), project, stream="job:old", version=version,
                              kind=kind, payload={"job_id": "old", "attempt": 1})
        cursor.execute("INSERT INTO jobs(workspace_id,id,project_id,kind,request_ref,meta,result_ref,status,version,current_attempt,source_position) "
                       "VALUES(%s,'old',%s,'fixture',%s,%s,%s,'done',2,1,%s)",
                       (workspace, project, Jsonb(reference), Jsonb({"retained": True}), Jsonb(reference), position))
        cursor.execute("INSERT INTO job_attempts(workspace_id,job_id,project_id,attempt,status,retry_reason) VALUES(%s,'old',%s,1,'done','retained')",
                       (workspace, project))
    return workspace, reference


def prove(binaries):
    import psycopg
    from psycopg import sql
    from psycopg.conninfo import make_conninfo

    with disposable_postgres(binaries) as dsn, psycopg.connect(dsn, autocommit=True) as admin:
        for role in ("aos_migrations", "aos_runtime"):
            admin.execute(sql.SQL("CREATE ROLE {} LOGIN NOSUPERUSER NOBYPASSRLS").format(sql.Identifier(role)))
        admin.execute(sql.SQL("GRANT CREATE ON DATABASE {} TO aos_migrations").format(sql.Identifier(admin.info.dbname)))
        runtime_dsn = make_conninfo(dsn, user="aos_runtime")
        with psycopg.connect(make_conninfo(dsn, user="aos_migrations"), autocommit=True) as migration, ExitStack() as deferred:
            from agentos.storage import query_schema
            deferred.enter_context(patch.object(query_schema, 'install', return_value=None))
            # Install the unchanged version-1 DDL/policies, without its successor.
            with patch("agentos.storage.schema._upgrade_current"):
                schema.install(migration, runtime_role="aos_runtime")
            assert migration.execute("SELECT version,digest FROM agentos.schema_versions").fetchall() == schema.expected_versions()[:1]
            rejected(psycopg.errors.InsufficientPrivilege, lambda: Database(runtime_dsn))
            with patch("agentos.storage.schema.V2_DDL", schema.V2_DDL + "SELECT 1/0;"):
                rejected(psycopg.errors.DivisionByZero, lambda: schema.install(migration, runtime_role="aos_runtime"))
            assert migration.execute("SELECT count(*) FROM pg_policies WHERE schemaname='agentos' AND policyname='administration'").fetchone()[0] == 0
            assert migration.execute("SELECT version,digest FROM agentos.schema_versions").fetchall() == schema.expected_versions()[:1]
            with patch("agentos.storage.schema._upgrade_current", side_effect=lambda conn, role, start=2: schema._upgrade_v2(conn, role)):
                schema.install(migration, runtime_role="aos_runtime")
            assert migration.execute("SELECT version,digest FROM agentos.schema_versions ORDER BY version").fetchall() == schema.expected_versions()[:2]
            rejected(StorageError, lambda: Database(runtime_dsn))
            with patch("agentos.storage.schema.V3_DDL", schema.V3_DDL + "SELECT 1/0;"):
                rejected(psycopg.errors.DivisionByZero, lambda: schema.install(migration, runtime_role="aos_runtime"))
            assert migration.execute("SELECT to_regclass('agentos.queue_entries')").fetchone()[0] is None
            with patch("agentos.storage.schema._upgrade_current", side_effect=lambda conn, role, start=3: schema._upgrade_v3(conn, role)):
                schema.install(migration, runtime_role="aos_runtime")
            assert migration.execute("SELECT version,digest FROM agentos.schema_versions ORDER BY version").fetchall() == schema.expected_versions()[:3]
            with patch("agentos.storage.schema.V4_DDL", schema.V4_DDL + "SELECT 1/0;"):
                rejected(psycopg.errors.DivisionByZero, lambda: schema.install(migration, runtime_role="aos_runtime"))
            assert migration.execute("SELECT is_nullable FROM information_schema.columns WHERE table_schema='agentos' "
                                     "AND table_name='journal' AND column_name='project_id'").fetchone()[0] == "NO"
            with patch("agentos.storage.schema._upgrade_current", side_effect=lambda conn, role, start=4: schema._upgrade_v4(conn, role)):
                schema.install(migration, runtime_role="aos_runtime")
            old_workspace, old_reference = old_job(migration)
            with migration.transaction():
                migration.execute("UPDATE agentos.jobs SET status='error' WHERE id='old'")
                rejected(psycopg.errors.RaiseException, lambda: schema.install(migration, runtime_role="aos_runtime"))
                raise psycopg.Rollback()
            with patch("agentos.storage.schema.V5_DDL", schema.V5_DDL + "SELECT 1/0;"):
                rejected(psycopg.errors.DivisionByZero, lambda: schema.install(migration, runtime_role="aos_runtime"))
            assert migration.execute("SELECT count(*) FROM information_schema.columns WHERE table_schema='agentos' "
                                     "AND table_name='jobs' AND column_name='accepted_at'").fetchone()[0] == 0
            with patch("agentos.storage.schema._upgrade_current", side_effect=lambda conn, role, start=5: schema._upgrade_v5(conn, role)):
                schema.install(migration, runtime_role="aos_runtime")
            with patch("agentos.storage.schema.V6_DDL", schema.V6_DDL + "SELECT 1/0;"):
                rejected(psycopg.errors.DivisionByZero, lambda: schema.install(migration, runtime_role="aos_runtime"))
            assert migration.execute("SELECT to_regclass('agentos.conversation_bindings')").fetchone()[0] is None
            with patch("agentos.storage.schema._upgrade_current", side_effect=lambda conn, role, start=6: schema._upgrade_v6(conn, role)):
                schema.install(migration, runtime_role="aos_runtime")
            from agentos.storage import replay_schema
            with patch("agentos.storage.replay_schema.DDL", replay_schema.DDL + "SELECT 1/0;"):
                rejected(psycopg.errors.DivisionByZero, lambda: schema.install(migration, runtime_role="aos_runtime"))
            assert migration.execute("SELECT to_regclass('agentos.request_replay')").fetchone()[0] is None
            with patch("agentos.storage.schema._upgrade_current", side_effect=lambda conn, role, start=7: replay_schema.install(conn, role)):
                schema.install(migration, runtime_role="aos_runtime")
            from agentos.storage import job_recovery_schema
            with patch("agentos.storage.job_recovery_schema.DDL", job_recovery_schema.DDL + "SELECT 1/0;"):
                rejected(psycopg.errors.DivisionByZero, lambda: schema.install(migration, runtime_role="aos_runtime"))
            assert migration.execute("SELECT to_regclass('agentos.job_recoveries')").fetchone()[0] is None
            with patch("agentos.storage.schema._upgrade_current", side_effect=lambda conn, role, start=8: job_recovery_schema.install(conn, role)):
                schema.install(migration, runtime_role="aos_runtime")
            from agentos.storage import deferral_schema
            with patch.object(deferral_schema, "DDL", deferral_schema.DDL + "SELECT 1/0;"):
                rejected(psycopg.errors.DivisionByZero, lambda: schema.install(migration, runtime_role="aos_runtime"))
            assert migration.execute("SELECT to_regclass('agentos.github_deferrals')").fetchone()[0] is None
            assert migration.execute("SELECT version,digest FROM agentos.schema_versions ORDER BY version").fetchall() == schema.expected_versions()[:8]
            with patch.object(schema, "_upgrade_current", side_effect=lambda conn, role, start=9: deferral_schema.install(conn, role)):
                schema.install(migration, runtime_role="aos_runtime")
            from agentos.storage import github_schema
            with patch.object(github_schema, "DDL", github_schema.DDL + "SELECT 1/0;"):
                rejected(psycopg.errors.DivisionByZero, lambda: schema.install(migration, runtime_role="aos_runtime"))
            assert migration.execute("SELECT to_regclass('agentos.github_webhook_deliveries'),to_regclass('agentos.github_repository_links')").fetchone() == (None, None)
            assert migration.execute("SELECT max(version) FROM agentos.schema_versions").fetchone()[0] == 9
            with patch.object(schema, "_upgrade_current", side_effect=lambda conn, role, start=10: github_schema.install(conn, role)):
                schema.install(migration, runtime_role="aos_runtime")
            from agentos.storage import process_schema
            with patch.object(process_schema, "DDL", process_schema.DDL + "SELECT 1/0;"):
                rejected(psycopg.errors.DivisionByZero, lambda: schema.install(migration, runtime_role="aos_runtime"))
            assert migration.execute("SELECT to_regclass('agentos.process_observations')").fetchone()[0] is None
            assert migration.execute("SELECT max(version) FROM agentos.schema_versions").fetchone()[0] == 10
            with patch.object(schema, "_upgrade_current", side_effect=lambda conn, role, start=11: process_schema.install(conn, role)):
                schema.install(migration, runtime_role="aos_runtime")
            from agentos.storage import admission_schema
            with patch.object(admission_schema, "DDL", admission_schema.DDL + "SELECT 1/0;"):
                rejected(psycopg.errors.DivisionByZero, lambda: schema.install(migration, runtime_role="aos_runtime"))
            assert migration.execute("SELECT to_regclass('agentos.admission_holds')").fetchone()[0] is None
            assert migration.execute("SELECT max(version) FROM agentos.schema_versions").fetchone()[0] == 11
            with patch.object(schema, "_upgrade_current", side_effect=lambda conn, role, start=12: admission_schema.install(conn, role)):
                schema.install(migration, runtime_role="aos_runtime")
            from agentos.storage import process_registry_schema
            with patch.object(process_registry_schema, "DDL", process_registry_schema.DDL + "SELECT 1/0;"):
                rejected(psycopg.errors.DivisionByZero, lambda: schema.install(migration, runtime_role="aos_runtime"))
            assert migration.execute("SELECT to_regclass('agentos.process_registry')").fetchone()[0] is None
            assert migration.execute("SELECT max(version) FROM agentos.schema_versions").fetchone()[0] == 12
            with patch.object(schema, "_upgrade_current", side_effect=lambda conn, role, start=13: process_registry_schema.install(conn, role)):
                schema.install(migration, runtime_role="aos_runtime")
            from agentos.storage import launch_schema
            with patch.object(launch_schema, "DDL", launch_schema.DDL + "SELECT 1/0;"):
                rejected(psycopg.errors.DivisionByZero, lambda: schema.install(migration, runtime_role="aos_runtime"))
            assert migration.execute("SELECT to_regclass('agentos.launch_reservations')").fetchone()[0] is None
            assert migration.execute("SELECT max(version) FROM agentos.schema_versions").fetchone()[0] == 13
            with patch.object(schema, "_upgrade_current", side_effect=lambda conn, role, start=14: launch_schema.install(conn, role)):
                schema.install(migration, runtime_role="aos_runtime")
            from agentos.storage import assessment_schema
            with patch.object(assessment_schema, "DDL", assessment_schema.DDL + "SELECT 1/0;"):
                rejected(psycopg.errors.DivisionByZero, lambda: schema.install(migration, runtime_role="aos_runtime"))
            assert migration.execute("SELECT to_regclass('agentos.admission_assessments')").fetchone()[0] is None
            assert migration.execute("SELECT max(version) FROM agentos.schema_versions").fetchone()[0] == 14
            with patch.object(schema, "_upgrade_current", side_effect=lambda conn, role, start=15: assessment_schema.install(conn, role)):
                schema.install(migration, runtime_role="aos_runtime")
            from agentos.storage import visibility_schema
            with patch.object(visibility_schema, "DDL", visibility_schema.DDL + "SELECT 1/0;"):
                rejected(psycopg.errors.DivisionByZero, lambda: schema.install(migration, runtime_role="aos_runtime"))
            assert migration.execute("SELECT to_regprocedure('agentos.workspace_visibility_complete()')").fetchone()[0] is None
            assert migration.execute("SELECT max(version) FROM agentos.schema_versions").fetchone()[0] == 15
            with patch.object(schema, "_upgrade_current", side_effect=lambda conn, role, start=16: visibility_schema.install(conn, role)):
                schema.install(migration, runtime_role="aos_runtime")
            from agentos.storage import capacity_schema
            with patch.object(capacity_schema, "DDL", capacity_schema.DDL + "SELECT 1/0;"):
                rejected(psycopg.errors.DivisionByZero, lambda: schema.install(migration, runtime_role="aos_runtime"))
            assert migration.execute("SELECT to_regclass('agentos.capacity_claims')").fetchone()[0] is None
            assert migration.execute("SELECT max(version) FROM agentos.schema_versions").fetchone()[0] == 16
            from agentos.storage import credential_schema, security_schema, launch_abort_schema, bearer_schema, connector_schema, action_schema, push_schema, github_runtime_schema
            with patch.object(credential_schema, "install", return_value=None), patch.object(security_schema, "install", return_value=None), patch.object(launch_abort_schema, "install", return_value=None), patch.object(bearer_schema, "install", return_value=None), patch.object(connector_schema, "install", return_value=None), patch.object(action_schema, "install", return_value=None), patch.object(push_schema, "install", return_value=None), patch.object(github_runtime_schema, "install", return_value=None):
                schema.install(migration, runtime_role="aos_runtime")
            assert migration.execute("SELECT max(version) FROM agentos.schema_versions").fetchone()[0] == 20
            with patch.object(credential_schema, "DDL", credential_schema.DDL + "SELECT 1/0;"):
                rejected(psycopg.errors.DivisionByZero, lambda: schema.install(migration, runtime_role="aos_runtime"))
            assert migration.execute("SELECT to_regclass('agentos.credential_history')").fetchone()[0] is None
            assert migration.execute("SELECT max(version) FROM agentos.schema_versions").fetchone()[0] == 20
            with patch.object(security_schema, "install", return_value=None), patch.object(launch_abort_schema, "install", return_value=None), patch.object(bearer_schema, "install", return_value=None), patch.object(connector_schema, "install", return_value=None), patch.object(action_schema, "install", return_value=None), patch.object(push_schema, "install", return_value=None), patch.object(github_runtime_schema, "install", return_value=None):
                schema.install(migration, runtime_role="aos_runtime")
            assert migration.execute("SELECT max(version) FROM agentos.schema_versions").fetchone()[0] == 21
            with patch.object(security_schema, "DDL", security_schema.DDL + "SELECT 1/0;"):
                rejected(psycopg.errors.DivisionByZero, lambda: schema.install(migration, runtime_role="aos_runtime"))
            assert migration.execute("SELECT to_regclass('agentos.security_history')").fetchone()[0] is None
            assert migration.execute("SELECT max(version) FROM agentos.schema_versions").fetchone()[0] == 21
            with patch.object(launch_abort_schema, "install", return_value=None), patch.object(bearer_schema, "install", return_value=None), patch.object(connector_schema, "install", return_value=None), patch.object(action_schema, "install", return_value=None), patch.object(push_schema, "install", return_value=None), patch.object(github_runtime_schema, "install", return_value=None):
                schema.install(migration, runtime_role="aos_runtime")
            assert migration.execute("SELECT max(version) FROM agentos.schema_versions").fetchone()[0] == 22
            with patch.object(launch_abort_schema, "DDL", launch_abort_schema.DDL + "SELECT 1/0;"):
                rejected(psycopg.errors.DivisionByZero, lambda: schema.install(migration, runtime_role="aos_runtime"))
            assert migration.execute("SELECT max(version) FROM agentos.schema_versions").fetchone()[0] == 22
            constraint = migration.execute("SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE "
                "conrelid='agentos.launch_reservations'::regclass AND conname='launch_reservations_status_check'").fetchone()[0]
            assert "aborted" not in constraint
            with patch.object(bearer_schema, "install", return_value=None), patch.object(connector_schema, "install", return_value=None), patch.object(action_schema, "install", return_value=None), patch.object(push_schema, "install", return_value=None), patch.object(github_runtime_schema, "install", return_value=None):
                schema.install(migration, runtime_role="aos_runtime")
            assert migration.execute("SELECT max(version) FROM agentos.schema_versions").fetchone()[0] == 23
            with patch.object(bearer_schema, "DDL", bearer_schema.DDL + "SELECT 1/0;"):
                rejected(psycopg.errors.DivisionByZero, lambda: schema.install(migration, runtime_role="aos_runtime"))
            assert migration.execute("SELECT to_regclass('agentos.bearer_credentials')").fetchone()[0] is None
            assert migration.execute("SELECT max(version) FROM agentos.schema_versions").fetchone()[0] == 23
            with patch.object(connector_schema, "install", return_value=None), patch.object(action_schema, "install", return_value=None), patch.object(push_schema, "install", return_value=None), patch.object(github_runtime_schema, "install", return_value=None):
                schema.install(migration, runtime_role="aos_runtime")
            with patch.object(connector_schema, "DDL", connector_schema.DDL + "SELECT 1/0;"):
                rejected(psycopg.errors.DivisionByZero, lambda: schema.install(migration, runtime_role="aos_runtime"))
            assert migration.execute("SELECT to_regclass('agentos.connector_records')").fetchone()[0] is None
            assert migration.execute("SELECT max(version) FROM agentos.schema_versions").fetchone()[0] == 24
            with patch.object(action_schema, "install", return_value=None), patch.object(push_schema, "install", return_value=None), patch.object(github_runtime_schema, "install", return_value=None):
                schema.install(migration, runtime_role="aos_runtime")
            with patch.object(action_schema, "DDL", action_schema.DDL + "SELECT 1/0;"):
                rejected(psycopg.errors.DivisionByZero, lambda: schema.install(migration, runtime_role="aos_runtime"))
            assert migration.execute("SELECT to_regclass('agentos.notification_actions')").fetchone()[0] is None
            assert migration.execute("SELECT max(version) FROM agentos.schema_versions").fetchone()[0] == 25
            with patch.object(push_schema, "install", return_value=None), patch.object(github_runtime_schema, "install", return_value=None):
                schema.install(migration, runtime_role="aos_runtime")
            with patch.object(push_schema, "DDL", push_schema.DDL + "SELECT 1/0;"):
                rejected(psycopg.errors.DivisionByZero, lambda: schema.install(migration, runtime_role="aos_runtime"))
            assert migration.execute("SELECT to_regclass('agentos.push_registrations')").fetchone()[0] is None
            assert migration.execute("SELECT max(version) FROM agentos.schema_versions").fetchone()[0] == 26
            with patch.object(github_runtime_schema, 'install', return_value=None):
                schema.install(migration, runtime_role='aos_runtime')
            with patch.object(github_runtime_schema, 'DDL', github_runtime_schema.DDL + 'SELECT 1/0;'):
                rejected(psycopg.errors.DivisionByZero, lambda: schema.install(migration, runtime_role='aos_runtime'))
            assert migration.execute("SELECT to_regclass('agentos.github_deliveries'),to_regclass('agentos.github_bindings')").fetchone() == (None, None)
            assert migration.execute('SELECT max(version) FROM agentos.schema_versions').fetchone()[0] == 27
            schema.install(migration, runtime_role="aos_runtime")
            assert migration.execute('SELECT max(version) FROM agentos.schema_versions').fetchone()[0] == 28
            deferred.close()
            with patch.object(query_schema, 'DDL', query_schema.DDL + 'SELECT 1/0;'):
                rejected(psycopg.errors.DivisionByZero, lambda: schema.install(migration, runtime_role='aos_runtime'))
            assert migration.execute('SELECT max(version) FROM agentos.schema_versions').fetchone()[0] == 28
            assert migration.execute("SELECT count(*) FROM information_schema.columns WHERE table_schema='agentos' "
                                     "AND table_name='graph_nodes' AND column_name='query_payload'").fetchone()[0] == 0
            schema.install(migration, runtime_role="aos_runtime")
            schema.install(migration, runtime_role="aos_runtime")
            assert migration.execute("SELECT status,meta FROM agentos.job_current WHERE id='old'").fetchone() == ("done", {"retained": True})
            assert migration.execute("SELECT result_ref,retry_reason FROM agentos.job_attempts WHERE job_id='old'").fetchone() == (old_reference, "retained")
            assert migration.execute("SELECT j.accepted_at=e.recorded_at FROM agentos.jobs j JOIN agentos.journal e "
                                     "ON e.workspace_id=j.workspace_id AND e.stream='job:old' AND e.kind='job.accepted' "
                                     "WHERE j.workspace_id=%s", (old_workspace,)).fetchone()[0]
            catalog = IdentityAdmin(migration)
            workspace = catalog.workspace("normal-role-administration")
            person = catalog.person(workspace, "fixture")
            principal = catalog.principal(workspace, person, provider="proof", subject="verified")
            project = catalog.project(workspace, "fixture")
            catalog.membership(workspace, project, principal, "reader")
            database = Database(runtime_dsn)
            try:
                from agentos.storage.bearer import CredentialAdmin, PostgresPrincipalStore
                from agentos.principals import PrincipalError
                catalog.principal(workspace, person, provider="legacy-agent-api", subject="normal-admin-bearer")
                issuer = CredentialAdmin(migration, workspace)
                _, token = issuer.create("normal-admin-bearer")
                resolver = PostgresPrincipalStore(database, workspace)
                assert resolver.resolve(token).principal_id == "normal-admin-bearer"
                issuer.revoke("normal-admin-bearer")
                rejected(PrincipalError, lambda: resolver.resolve(token))
                scope = database.resolve_verified_identity(workspace, provider="proof", subject="verified")
                assert scope.principal == principal
                with database.transaction(scope) as conn:
                    assert conn.execute("SELECT count(*) AS n FROM projects").fetchone()["n"] == 1
                    rejected(psycopg.errors.InsufficientPrivilege,
                             lambda: conn.execute("UPDATE memberships SET role='owner'"))
                catalog.revoke(workspace, principal)
                rejected(StorageError, lambda: database.resolve_verified_identity(workspace, provider="proof", subject="verified"))
            finally:
                database.close()
            admin.execute("GRANT aos_migrations TO aos_runtime")
            rejected(StorageError, lambda: Database(runtime_dsn))
            rejected(ValueError, lambda: schema.install(migration, runtime_role="aos_runtime"))
        return {"schema": "agentos.schema-upgrade-proof.v1", "upgraded_from": 1, "upgraded_to": schema.VERSION,
                "failed_upgrade_fully_rolled_back": True, "idempotent_install": True,
                "administration_without_superuser_or_bypassrls": True, "runtime_cannot_change_memberships": True,
                "runtime_owner_membership_refused": True, "production_connected": False}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--postgres-bin", type=Path, required=True)
    print(json.dumps(prove(parser.parse_args().postgres_bin), indent=2))
