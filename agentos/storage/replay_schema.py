"""Protected HTTP replay ledger; responses are not graph or analytics facts."""

import hashlib


DDL = """
CREATE TABLE agentos.request_replay(
 workspace_id uuid NOT NULL, principal_id uuid NOT NULL, key text NOT NULL,
 route text NOT NULL, request_digest text NOT NULL,
 state text NOT NULL CHECK(state IN ('pending','completed','ambiguous')),
 owner_instance text NOT NULL, response_status integer, response_json text,
 created_at double precision NOT NULL, updated_at double precision NOT NULL,
 PRIMARY KEY(workspace_id,principal_id,key),
 FOREIGN KEY(workspace_id,principal_id) REFERENCES agentos.principals(workspace_id,id),
 CHECK(state<>'completed' OR (response_status BETWEEN 100 AND 599 AND response_json IS NOT NULL)));
CREATE TABLE agentos.replay_import_rows(
 workspace_id uuid NOT NULL REFERENCES agentos.workspaces(id),
 source_table text NOT NULL CHECK(source_table IN ('agent_api_idempotency','agent_api_scoped_idempotency')),
 principal_id text NOT NULL, key text NOT NULL, body bytea NOT NULL, digest text NOT NULL,
 mapped_principal uuid,
 PRIMARY KEY(workspace_id,source_table,principal_id,key),
 FOREIGN KEY(workspace_id,mapped_principal) REFERENCES agentos.principals(workspace_id,id));
CREATE TABLE agentos.replay_imports(
 workspace_id uuid PRIMARY KEY REFERENCES agentos.workspaces(id),
 row_count bigint NOT NULL, digest text NOT NULL);
ALTER TABLE agentos.request_replay ENABLE ROW LEVEL SECURITY;
ALTER TABLE agentos.request_replay FORCE ROW LEVEL SECURITY;
CREATE POLICY scope ON agentos.request_replay USING (
 workspace_id=nullif(current_setting('agentos.workspace_id',true),'')::uuid
 AND principal_id=nullif(current_setting('agentos.principal_id',true),'')::uuid
 AND EXISTS(SELECT 1 FROM agentos.principals p WHERE p.workspace_id=request_replay.workspace_id
 AND p.id=request_replay.principal_id AND NOT p.revoked));
ALTER TABLE agentos.replay_import_rows ENABLE ROW LEVEL SECURITY;
ALTER TABLE agentos.replay_import_rows FORCE ROW LEVEL SECURITY;
ALTER TABLE agentos.replay_imports ENABLE ROW LEVEL SECURITY;
ALTER TABLE agentos.replay_imports FORCE ROW LEVEL SECURITY;
CREATE FUNCTION agentos.unknown_replay_owner(request_key text) RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,agentos AS $$
BEGIN
 PERFORM agentos.require_access(NULL,false);
 RETURN EXISTS(SELECT 1 FROM agentos.replay_import_rows
 WHERE workspace_id=nullif(current_setting('agentos.workspace_id',true),'')::uuid
 AND source_table='agent_api_idempotency' AND key=request_key);
END $$;
REVOKE ALL ON FUNCTION agentos.unknown_replay_owner(text) FROM PUBLIC;
"""
DIGEST = hashlib.sha256((DDL + "replay-administration-and-runtime-grants.v1").encode()).hexdigest()


def install(conn, runtime_role):
    from psycopg import sql

    conn.execute(DDL)
    owner = conn.execute("SELECT r.rolname FROM pg_namespace n JOIN pg_roles r ON r.oid=n.nspowner WHERE n.nspname='agentos'").fetchone()[0]
    for table in ("request_replay", "replay_import_rows", "replay_imports"):
        conn.execute(sql.SQL("CREATE POLICY administration ON {} TO {} USING(true) WITH CHECK(true)").format(
            sql.Identifier("agentos", table), sql.Identifier(owner)))
    conn.execute(sql.SQL("GRANT SELECT,INSERT,UPDATE ON agentos.request_replay TO {}").format(sql.Identifier(runtime_role)))
    conn.execute(sql.SQL("GRANT EXECUTE ON FUNCTION agentos.unknown_replay_owner(text) TO {}").format(sql.Identifier(runtime_role)))
    conn.execute("INSERT INTO agentos.schema_versions VALUES(7,%s)", (DIGEST,))
