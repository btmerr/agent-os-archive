#!/usr/bin/env python3
"""Qualify incremental, scoped exports and reproducible offline report behavior."""

import argparse
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agentos.storage.database import Database, Scope, StorageError
from agentos.storage.identity import IdentityAdmin
from agentos.storage.schema import install
from agentos.storage.graph import GraphStore
from agentos.storage.exports import export_project, read_manifest
from agentos.storage.analytics import run_report
from tools.postgres_rehearsal import disposable_postgres
from tools.postgres_core_proof import rejected

# Optional extras this proof needs; the release runner reports a missing
# one as unavailable runtime, not as a product failure.
REQUIRED_EXTRAS = (("duckdb", "analytics"),)


def prove(binaries):
    import psycopg
    from psycopg.conninfo import make_conninfo

    with TemporaryDirectory(prefix="aos-analytics-") as temporary, disposable_postgres(binaries) as dsn:
        root = Path(temporary)
        with psycopg.connect(dsn, autocommit=True) as admin:
            admin.execute("CREATE ROLE aos_runtime LOGIN NOSUPERUSER NOBYPASSRLS")
            install(admin, runtime_role="aos_runtime")
            catalog = IdentityAdmin(admin)
            workspace = catalog.workspace("exports")
            person = catalog.person(workspace, "fixture")
            principal = catalog.principal(workspace, person, provider="proof", subject="fixture")
            other = catalog.principal(workspace, person, provider="proof", subject="other")
            project, private = catalog.project(workspace, "visible"), catalog.project(workspace, "private")
            catalog.membership(workspace, project, principal, "owner")
            catalog.membership(workspace, private, other, "owner")
            scope = Scope(workspace, principal)
            runtime_dsn = make_conninfo(dsn, user="aos_runtime")
            database = Database(runtime_dsn)
            try:
                with database.transaction(scope) as conn:
                    graph = GraphStore(conn, scope, project)
                    mission = graph.put_node("Mission", {"goal": "not exported", "credential": "SECRET-FIXTURE"}, {"creator": "fixture"})
                    run = graph.put_node("Run", {"raw_transcript": "SECRET-FIXTURE"}, {"creator": "fixture"})
                    graph.put_edge(mission.id, run.id, "executed_as")
                first = export_project(runtime_dsn, scope, project, root)
                initial = run_report(first)
                assert initial["missions_with_merge_receipts"] == 0 and initial["cost"]["total_usd"] is None
                assert initial["cost"]["runs"] == 1 and initial["cost"]["priced_runs"] == 0
                with database.transaction(scope) as conn:
                    graph = GraphStore(conn, scope, project)
                    receipt = graph.put_node("Receipt", {"effect": "merge", "run": run.id}, {"creator": "fixture"})
                    graph.put_edge(receipt.id, run.id, "receipt_of")
                    graph.put_node("Event", {"kind": "run.usage", "cost_usd": 123}, {"creator": "fixture"})
                    # Unlinked usage is not evidence for this Run.
                second = export_project(runtime_dsn, scope, project, root, previous=first.name)
                updated = run_report(second)
                assert updated["missions_with_merge_receipts"] == 1
                assert updated["cost"]["total_usd"] is None
                assert run_report(first) == initial and run_report(second) == updated
                assert read_manifest(second)["files"]["nodes"]["rows"] == 2
                empty = export_project(runtime_dsn, scope, project, root, previous=second.name)
                assert all(item["rows"] == 0 for item in read_manifest(empty)["files"].values())
                with database.transaction(scope) as conn:
                    graph = GraphStore(conn, scope, project)
                    usage = graph.put_node("Event", {"kind": "run.usage", "cost_usd": 2.5}, {"creator": "fixture"})
                    graph.put_edge(run.id, usage.id, "produced")
                priced = export_project(runtime_dsn, scope, project, root, previous=empty.name)
                assert run_report(priced)["cost"]["total_usd"] == 2.5
                assert run_report(first) == initial
                before = sorted(path.name for path in root.iterdir())
                with patch("agentos.storage.exports._parquet", side_effect=RuntimeError("conversion-crash")):
                    rejected(RuntimeError, lambda: export_project(runtime_dsn, scope, project, root, previous=empty.name))
                assert sorted(path.name for path in root.iterdir()) == before
                rejected(psycopg.errors.InsufficientPrivilege, lambda: export_project(runtime_dsn, scope, private, root))
                rejected(StorageError, lambda: export_project(runtime_dsn, Scope(workspace, other), private, root, previous=second.name))
                catalog.membership(workspace, private, principal, "reader")
                rejected(StorageError, lambda: export_project(runtime_dsn, scope, project, root, previous=second.name))
                import duckdb
                with duckdb.connect() as reader:
                    rows = reader.execute("SELECT * FROM read_parquet(?)", [str(first / "nodes.parquet")]).fetchall()
                    assert "SECRET-FIXTURE" not in repr(rows)
                victim = second / "edges.parquet"
                victim.write_bytes(b"corrupt")
                rejected(StorageError, lambda: read_manifest(second))
            finally:
                database.close()
        return {"schema": "agentos.analytics-proof.v1", "incremental_and_empty_deltas": True,
                "linked_receipts_required": True, "missing_cost_not_zero": True, "reports_reproduce": True,
                "partial_export_not_published": True, "cross_scope_and_permission_change_refused": True,
                "raw_body_excluded": True, "file_corruption_detected": True,
                "production_connected": False}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--postgres-bin", type=Path, required=True)
    print(json.dumps(prove(parser.parse_args().postgres_bin), indent=2))
