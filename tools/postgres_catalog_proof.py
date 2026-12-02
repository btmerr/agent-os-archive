#!/usr/bin/env python3
"""Prove catalog history, grant rollback, revocation and legacy baselines locally."""

import argparse
import json
from pathlib import Path
import sys
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agentos.storage import catalog, journal
from agentos.storage.database import Database, Scope, StorageError
from agentos.storage.identity import IdentityAdmin
from agentos.storage.workflow import WorkflowStore
from tools.postgres_rehearsal import native_fixture
from tools.postgres_core_proof import rejected


def prove(binaries):
    import psycopg
    from psycopg.conninfo import make_conninfo

    with native_fixture(binaries) as (dsn, admin):
        identity = IdentityAdmin(admin)
        workspace = identity.workspace("catalog proof")
        person = identity.person(workspace, "explicit person")
        principal = identity.principal(workspace, person, provider="verified", subject="one")
        project = identity.project(workspace, "member project")
        identity.membership(workspace, project, principal, "reader")
        assert catalog.baseline(admin, workspace)["baselined_rows"] == 0
        before = admin.execute("SELECT position FROM agentos.journal_heads WHERE workspace_id=%s", (workspace,)).fetchone()[0]
        identity.membership(workspace, project, principal, "reader")
        assert admin.execute("SELECT position FROM agentos.journal_heads WHERE workspace_id=%s", (workspace,)).fetchone()[0] == before
        with patch("agentos.storage.catalog._append", side_effect=RuntimeError("audit write failed")):
            rejected(RuntimeError, lambda: identity.membership(workspace, project, principal, "owner"))
            rejected(RuntimeError, lambda: identity.revoke(workspace, principal))
        assert admin.execute("SELECT role FROM agentos.memberships WHERE workspace_id=%s", (workspace,)).fetchone()[0] == "reader"
        runtime = Database(make_conninfo(dsn, user="aos_runtime"))
        scope = Scope(workspace, principal)
        try:
            assert runtime.resolve_verified_identity(workspace, provider="verified", subject="one") == scope
            with runtime.transaction(scope) as conn:
                assert conn.execute("SELECT count(*) AS n FROM journal").fetchone()["n"] == 0
            with runtime.transaction(scope) as conn:
                rejected(psycopg.errors.InsufficientPrivilege, lambda: journal._append(
                    conn, workspace, None, None, stream="forged", version=0, kind="catalog.changed", payload={}))
            identity.membership(workspace, project, principal, "owner")
            WorkflowStore(runtime).create(scope, project, mission_id="audited", goal="fixture", key="create")
            identity.remove_membership(workspace, project, principal)
            rejected(psycopg.errors.InsufficientPrivilege, lambda: WorkflowStore(runtime).get(scope, project, "audited"))
            identity.membership(workspace, project, principal, "reader")
            with admin.transaction():
                admin.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
                assert catalog.comparison(admin, workspace)["equal"]
                assert journal.verify(admin, workspace)["healthy"]
            with admin.transaction():
                admin.execute("UPDATE agentos.memberships SET role='owner' WHERE workspace_id=%s", (workspace,))
                assert not catalog.comparison(admin, workspace)["equal"]
                rejected(StorageError, lambda: catalog.baseline(admin, workspace))
                rejected(StorageError, lambda: identity.membership(workspace, project, principal, "reader"))
                raise psycopg.Rollback()
            identity.revoke(workspace, principal)
            rejected(StorageError, lambda: runtime.resolve_verified_identity(workspace, provider="verified", subject="one"))
        finally:
            runtime.close()
        # Model a version-3 catalog: row state exists but no lifecycle facts yet.
        with patch("agentos.storage.identity.record"):
            old = identity.workspace("pre-history workspace")
            old_person = identity.person(old, "retained name")
            identity.principal(old, old_person, provider="old", subject="exact unchanged subject")
        with admin.transaction():
            admin.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            assert not catalog.comparison(admin, old)["equal"]
        adopted = catalog.baseline(admin, old)
        assert adopted["equal"] and adopted["baselined_rows"] == 3
        assert catalog.baseline(admin, old)["baselined_rows"] == 0
        return {"schema": "agentos.catalog-history-proof.v1", "mutation_and_audit_atomic": True,
                "runtime_catalog_read_and_forgery_denied": True, "membership_removal_and_revocation_enforced": True,
                "cold_replay_equal": True, "drift_not_blessed": True, "legacy_baseline_preserves_identity": True,
                "production_connected": False}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--postgres-bin", type=Path, required=True)
    print(json.dumps(prove(parser.parse_args().postgres_bin), indent=2))
