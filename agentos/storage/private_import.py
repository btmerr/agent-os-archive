"""Shared authority and empty-target checks for protected legacy history."""

from .database import StorageError, require_project

DOMAINS = {
    "credential": ("credential_history", ["credential.baseline", "credential.imported"]),
    "security": ("security_history", ["credential.security.baseline", "credential.security.imported"]),
}


def require_empty(conn, scope, anchor_project, domain):
    """Caller owns the transaction; its workspace lock serializes adoption."""
    from psycopg import sql
    from psycopg.rows import dict_row

    table, kinds = DOMAINS[domain]
    if not conn.execute("SELECT pg_has_role(current_user,nspowner,'MEMBER') FROM pg_namespace WHERE nspname='agentos'").fetchone()[0]:
        raise StorageError(f"storage.{domain}_migration_authority_required")
    conn.execute("SET LOCAL search_path TO agentos,pg_catalog")
    conn.execute("SELECT set_config('agentos.workspace_id',%s,true),set_config('agentos.principal_id',%s,true)",
                 (str(scope.workspace), str(scope.principal)))
    with conn.cursor(row_factory=dict_row) as runtime:
        require_project(runtime, scope, anchor_project, write=True)
        if not runtime.execute("SELECT workspace_visibility_complete() AS complete").fetchone()["complete"]:
            raise StorageError(f"storage.{domain}_visibility_incomplete")
        if (runtime.execute(sql.SQL("SELECT 1 FROM {} WHERE workspace_id=%s LIMIT 1").format(sql.Identifier(table)), (scope.workspace,)).fetchone()
                or runtime.execute("SELECT 1 FROM journal WHERE workspace_id=%s AND kind=ANY(%s) LIMIT 1", (scope.workspace, kinds)).fetchone()):
            raise StorageError(f"storage.{domain}_target_not_empty")
