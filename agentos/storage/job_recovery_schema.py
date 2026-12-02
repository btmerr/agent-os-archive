"""Version 8: retain each consumed in-attempt recovery budget slot."""

import hashlib


DDL = """
ALTER TABLE agentos.job_attempts ADD CONSTRAINT attempt_full_identity UNIQUE(workspace_id,project_id,job_id,attempt);
CREATE TABLE agentos.job_recoveries(
 workspace_id uuid NOT NULL, project_id uuid NOT NULL, job_id text NOT NULL,
 id uuid NOT NULL, attempt integer NOT NULL, key text NOT NULL, digest text NOT NULL,
 retry_class text NOT NULL, trigger_ref jsonb NOT NULL, reserved_at timestamptz NOT NULL DEFAULT clock_timestamp(),
 source_position bigint NOT NULL,
 PRIMARY KEY(workspace_id,id), UNIQUE(workspace_id,job_id,key),
 FOREIGN KEY(workspace_id,project_id,job_id,attempt) REFERENCES agentos.job_attempts(workspace_id,project_id,job_id,attempt),
 FOREIGN KEY(workspace_id,source_position) REFERENCES agentos.journal(workspace_id,position));
CREATE INDEX job_recoveries_budget ON agentos.job_recoveries(workspace_id,job_id,retry_class);
CREATE INDEX job_recoveries_page ON agentos.job_recoveries(workspace_id,project_id,job_id,source_position);
ALTER TABLE agentos.job_recoveries ENABLE ROW LEVEL SECURITY;
ALTER TABLE agentos.job_recoveries FORCE ROW LEVEL SECURITY;
CREATE POLICY scope ON agentos.job_recoveries USING (
 workspace_id=nullif(current_setting('agentos.workspace_id',true),'')::uuid
 AND EXISTS(SELECT 1 FROM agentos.memberships m JOIN agentos.principals p
 ON p.workspace_id=m.workspace_id AND p.id=m.principal_id
 WHERE m.workspace_id=job_recoveries.workspace_id AND m.project_id=job_recoveries.project_id
 AND m.principal_id=nullif(current_setting('agentos.principal_id',true),'')::uuid AND NOT p.revoked)
) WITH CHECK (
 workspace_id=nullif(current_setting('agentos.workspace_id',true),'')::uuid
 AND EXISTS(SELECT 1 FROM agentos.memberships m JOIN agentos.principals p
 ON p.workspace_id=m.workspace_id AND p.id=m.principal_id
 WHERE m.workspace_id=job_recoveries.workspace_id AND m.project_id=job_recoveries.project_id
 AND m.principal_id=nullif(current_setting('agentos.principal_id',true),'')::uuid
 AND NOT p.revoked AND m.role IN ('writer','owner')));
"""
DIGEST = hashlib.sha256((DDL + "recovery-administration-and-runtime-grants.v1").encode()).hexdigest()


def install(conn, runtime_role):
    from psycopg import sql

    conn.execute(DDL)
    owner = conn.execute("SELECT r.rolname FROM pg_namespace n JOIN pg_roles r ON r.oid=n.nspowner WHERE n.nspname='agentos'").fetchone()[0]
    conn.execute(sql.SQL("CREATE POLICY administration ON agentos.job_recoveries TO {} USING(true) WITH CHECK(true)").format(sql.Identifier(owner)))
    conn.execute(sql.SQL("GRANT SELECT,INSERT ON agentos.job_recoveries TO {}").format(sql.Identifier(runtime_role)))
    conn.execute("INSERT INTO agentos.schema_versions VALUES(8,%s)", (DIGEST,))
