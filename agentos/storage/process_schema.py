"""Version 11: historical process observations, never a live process registry."""

import hashlib


DDL = """
CREATE TABLE agentos.process_observations(
 workspace_id uuid NOT NULL, project_id uuid NOT NULL, run_id text NOT NULL,
 kind text NOT NULL CHECK(kind IN ('process','idle_sample')),
 recorded_status text, observed_at text,
 graph_run_present boolean NOT NULL, process_row_present boolean NOT NULL,
 evidence_only boolean NOT NULL DEFAULT true CHECK(evidence_only),
 source_position bigint NOT NULL,
 PRIMARY KEY(workspace_id,run_id,kind), UNIQUE(workspace_id,source_position),
 FOREIGN KEY(workspace_id,project_id) REFERENCES agentos.projects(workspace_id,id),
 FOREIGN KEY(workspace_id,source_position) REFERENCES agentos.journal(workspace_id,position));
CREATE INDEX process_observations_page ON agentos.process_observations(workspace_id,project_id,run_id,kind);
ALTER TABLE agentos.process_observations ENABLE ROW LEVEL SECURITY;
ALTER TABLE agentos.process_observations FORCE ROW LEVEL SECURITY;
CREATE POLICY scope ON agentos.process_observations FOR SELECT USING (
 workspace_id=nullif(current_setting('agentos.workspace_id',true),'')::uuid
 AND project_id IN (SELECT id FROM agentos.projects WHERE workspace_id=process_observations.workspace_id));
"""
DIGEST = hashlib.sha256((DDL + "historical-process-owner-import-runtime-read.v1").encode()).hexdigest()


def install(conn, runtime_role):
    from psycopg import sql

    conn.execute(DDL)
    owner = conn.execute("SELECT pg_get_userbyid(nspowner) FROM pg_namespace WHERE nspname='agentos'").fetchone()[0]
    conn.execute(sql.SQL("CREATE POLICY administration ON agentos.process_observations TO {} USING(true) WITH CHECK(true)").format(sql.Identifier(owner)))
    conn.execute(sql.SQL("GRANT SELECT ON agentos.process_observations TO {}").format(sql.Identifier(runtime_role)))
    conn.execute("INSERT INTO agentos.schema_versions VALUES(11,%s)", (DIGEST,))
