"""Version 24: private native bearer authority and narrow authentication reads."""

import hashlib

DDL = """
ALTER TABLE agentos.journal DROP CONSTRAINT catalog_journal_scope;
ALTER TABLE agentos.journal ADD CONSTRAINT catalog_journal_scope CHECK (
 (project_id IS NOT NULL AND principal_id IS NOT NULL AND kind NOT LIKE 'catalog.%' AND kind<>'credential.bearer')
 OR (project_id IS NULL AND principal_id IS NULL AND kind IN ('catalog.changed','credential.bearer')));
CREATE TABLE agentos.bearer_credentials(
 workspace_id uuid NOT NULL, principal_id uuid NOT NULL,
 token_hash text NOT NULL CHECK(token_hash ~ '^[0-9a-f]{64}$'),
 version bigint NOT NULL CHECK(version>=0), metadata jsonb NOT NULL, source_position bigint NOT NULL,
 PRIMARY KEY(workspace_id,principal_id), UNIQUE(token_hash),
 FOREIGN KEY(workspace_id,principal_id) REFERENCES agentos.principals(workspace_id,id),
 FOREIGN KEY(workspace_id,source_position) REFERENCES agentos.journal(workspace_id,position),
 CHECK(jsonb_typeof(metadata)='object'
  AND metadata ?& ARRAY['principal_id','scope','expires_at','created_at','rotated_at','revoked_at','owner','epoch','fenced']
  AND metadata - ARRAY['principal_id','scope','expires_at','created_at','rotated_at','revoked_at','owner','epoch','fenced']='{}'::jsonb
  AND jsonb_typeof(metadata->'principal_id')='string' AND jsonb_typeof(metadata->'scope')='string'
  AND metadata->>'scope' IN ('full','read-only') AND jsonb_typeof(metadata->'owner')='boolean'
  AND jsonb_typeof(metadata->'fenced')='boolean' AND jsonb_typeof(metadata->'epoch')='number'
  AND metadata->>'epoch' ~ '^(0|[1-9][0-9]*)$'
  AND jsonb_typeof(metadata->'expires_at') IN ('string','null') AND jsonb_typeof(metadata->'revoked_at') IN ('string','null')
  AND jsonb_typeof(metadata->'created_at')='string' AND jsonb_typeof(metadata->'rotated_at')='string'));
CREATE TABLE agentos.bearer_history(
 workspace_id uuid NOT NULL, principal_id uuid NOT NULL, version bigint NOT NULL CHECK(version>=0),
 archive jsonb NOT NULL, source_position bigint NOT NULL,
 PRIMARY KEY(workspace_id,principal_id,version), UNIQUE(workspace_id,source_position),
 FOREIGN KEY(workspace_id,principal_id) REFERENCES agentos.principals(workspace_id,id),
 FOREIGN KEY(workspace_id,source_position) REFERENCES agentos.journal(workspace_id,position));
ALTER TABLE agentos.bearer_credentials ENABLE ROW LEVEL SECURITY;
ALTER TABLE agentos.bearer_credentials FORCE ROW LEVEL SECURITY;
ALTER TABLE agentos.bearer_history ENABLE ROW LEVEL SECURITY;
ALTER TABLE agentos.bearer_history FORCE ROW LEVEL SECURITY;
CREATE FUNCTION agentos.bearer_configured(target uuid) RETURNS boolean
 LANGUAGE sql SECURITY DEFINER SET search_path=pg_catalog,agentos AS $$
 SELECT EXISTS(SELECT 1 FROM agentos.bearer_credentials WHERE workspace_id=target)
$$;
CREATE FUNCTION agentos.resolve_bearer(target uuid, digest text, required_scope text) RETURNS jsonb
 LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,agentos AS $$
DECLARE observed_metadata jsonb; disabled boolean;
BEGIN
 IF required_scope NOT IN ('full','read-only') OR required_scope IS NULL THEN
  RETURN jsonb_build_object('error','principal_scope_invalid');
 END IF;
 SELECT c.metadata,p.revoked INTO observed_metadata,disabled FROM agentos.bearer_credentials c
 JOIN agentos.principals p ON p.workspace_id=c.workspace_id AND p.id=c.principal_id
 WHERE c.workspace_id=target AND c.token_hash=digest AND p.provider='legacy-agent-api'
 AND p.subject=c.metadata->>'principal_id';
 IF observed_metadata IS NULL THEN RETURN jsonb_build_object('error','unauthorized'); END IF;
 IF disabled OR observed_metadata->>'revoked_at' IS NOT NULL THEN
  RETURN jsonb_build_object('error','credential_revoked');
 END IF;
 IF (observed_metadata->>'fenced')::boolean THEN RETURN jsonb_build_object('error','credential_reconciliation_required'); END IF;
 IF (observed_metadata->>'expires_at')::timestamptz <= clock_timestamp() THEN
  RETURN jsonb_build_object('error','credential_expired');
 END IF;
 IF required_scope='full' AND observed_metadata->>'scope'<>'full' THEN
  RETURN jsonb_build_object('error','insufficient_scope');
 END IF;
 RETURN observed_metadata - 'fenced' - 'epoch';
END $$;
REVOKE ALL ON FUNCTION agentos.bearer_configured(uuid) FROM PUBLIC;
REVOKE ALL ON FUNCTION agentos.resolve_bearer(uuid,text,text) FROM PUBLIC;
"""
DIGEST = hashlib.sha256((DDL + "administration-only-tables-runtime-resolver.v1").encode()).hexdigest()


def install(conn, runtime_role):
    from psycopg import sql
    conn.execute(DDL)
    owner = conn.execute("SELECT pg_get_userbyid(nspowner) FROM pg_namespace WHERE nspname='agentos'").fetchone()[0]
    for table in ("bearer_credentials", "bearer_history"):
        conn.execute(sql.SQL("CREATE POLICY administration ON agentos.{} TO {} USING(true) WITH CHECK(true)")
            .format(sql.Identifier(table), sql.Identifier(owner)))
    conn.execute(sql.SQL("GRANT EXECUTE ON FUNCTION agentos.bearer_configured(uuid), "
        "agentos.resolve_bearer(uuid,text,text) TO {}").format(sql.Identifier(runtime_role)))
    conn.execute("INSERT INTO agentos.schema_versions VALUES(24,%s)", (DIGEST,))
