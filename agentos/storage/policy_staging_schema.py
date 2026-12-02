"""Version 18: preserved policy recovery evidence with no activation path."""

import hashlib

DDL = """
CREATE TABLE agentos.policy_staging(
 workspace_id uuid NOT NULL, project_id uuid NOT NULL, source_key text NOT NULL,
 event_id text, graph_event_id text, body jsonb NOT NULL,
 status text NOT NULL CHECK(status='reconciliation_required'), source_position bigint NOT NULL,
 PRIMARY KEY(workspace_id,source_key), UNIQUE(workspace_id,source_position),
 FOREIGN KEY(workspace_id,project_id) REFERENCES agentos.projects(workspace_id,id),
 FOREIGN KEY(workspace_id,graph_event_id) REFERENCES agentos.graph_nodes(workspace_id,id),
 FOREIGN KEY(workspace_id,source_position) REFERENCES agentos.journal(workspace_id,position));
CREATE INDEX policy_staging_page ON agentos.policy_staging(workspace_id,project_id,source_key);
ALTER TABLE agentos.policy_staging ENABLE ROW LEVEL SECURITY;
ALTER TABLE agentos.policy_staging FORCE ROW LEVEL SECURITY;
CREATE POLICY scope ON agentos.policy_staging FOR SELECT USING (
 workspace_id=nullif(current_setting('agentos.workspace_id',true),'')::uuid
 AND project_id IN (SELECT id FROM agentos.projects WHERE workspace_id=policy_staging.workspace_id));
"""
DIGEST = hashlib.sha256((DDL + "policy-staging-preservation-only.v1").encode()).hexdigest()


def install(conn, runtime_role):
    from psycopg import sql

    conn.execute(DDL)
    owner = conn.execute("SELECT pg_get_userbyid(nspowner) FROM pg_namespace WHERE nspname='agentos'").fetchone()[0]
    table = sql.Identifier("agentos", "policy_staging")
    conn.execute(sql.SQL("CREATE POLICY administration ON {} TO {} USING(true) WITH CHECK(true)").format(table, sql.Identifier(owner)))
    conn.execute(sql.SQL("GRANT SELECT ON {} TO {}").format(table, sql.Identifier(runtime_role)))
    conn.execute("INSERT INTO agentos.schema_versions VALUES(18,%s)", (DIGEST,))
