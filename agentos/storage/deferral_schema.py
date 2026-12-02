"""Version 9: retained GitHub holds, readable but never runnable by the runtime."""

import hashlib


DDL = """
CREATE TABLE agentos.github_deferrals(
 workspace_id uuid NOT NULL, project_id uuid NOT NULL,
 run_id text NOT NULL, stage text NOT NULL, mission_id text NOT NULL,
 not_before bigint NOT NULL, delegated_by text,
 status text NOT NULL DEFAULT 'reconciliation_required' CHECK(status='reconciliation_required'),
 source_position bigint NOT NULL,
 PRIMARY KEY(workspace_id,run_id,stage), UNIQUE(workspace_id,source_position),
 FOREIGN KEY(workspace_id,project_id) REFERENCES agentos.projects(workspace_id,id),
 FOREIGN KEY(workspace_id,run_id) REFERENCES agentos.graph_nodes(workspace_id,id),
 FOREIGN KEY(workspace_id,mission_id) REFERENCES agentos.missions(workspace_id,id),
 FOREIGN KEY(workspace_id,source_position) REFERENCES agentos.journal(workspace_id,position));
CREATE INDEX github_deferrals_page ON agentos.github_deferrals(workspace_id,project_id,run_id,stage);
ALTER TABLE agentos.github_deferrals ENABLE ROW LEVEL SECURITY;
ALTER TABLE agentos.github_deferrals FORCE ROW LEVEL SECURITY;
CREATE POLICY scope ON agentos.github_deferrals FOR SELECT USING (
 workspace_id=nullif(current_setting('agentos.workspace_id',true),'')::uuid
 AND project_id IN (SELECT id FROM agentos.projects WHERE workspace_id=github_deferrals.workspace_id));
"""
DIGEST = hashlib.sha256((DDL + "deferral-owner-import-runtime-read.v1").encode()).hexdigest()


def install(conn, runtime_role):
    from psycopg import sql

    conn.execute(DDL)
    owner = conn.execute("SELECT pg_get_userbyid(nspowner) FROM pg_namespace WHERE nspname='agentos'").fetchone()[0]
    conn.execute(sql.SQL("CREATE POLICY administration ON agentos.github_deferrals TO {} USING(true) WITH CHECK(true)").format(sql.Identifier(owner)))
    conn.execute(sql.SQL("GRANT SELECT ON agentos.github_deferrals TO {}").format(sql.Identifier(runtime_role)))
    conn.execute("INSERT INTO agentos.schema_versions VALUES(9,%s)", (DIGEST,))
