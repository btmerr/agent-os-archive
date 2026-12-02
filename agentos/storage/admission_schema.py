"""Version 12: retained admission records with no claim or launch authority."""

import hashlib


DDL = """
CREATE TABLE agentos.admission_holds(
 workspace_id uuid NOT NULL, project_id uuid NOT NULL, mission_id text NOT NULL,
 kind text NOT NULL CHECK(kind IN ('reservation','claim','assessment','claim_evidence')),
 source_id text NOT NULL, recorded_run_id text, run_evidence_present boolean,
 evidence_id text, workflow_version bigint CHECK(workflow_version>=0),
 status text NOT NULL CHECK(status='reconciliation_required'), source_position bigint NOT NULL,
 PRIMARY KEY(workspace_id,kind,source_id), UNIQUE(workspace_id,source_position),
 FOREIGN KEY(workspace_id,mission_id) REFERENCES agentos.missions(workspace_id,id),
 FOREIGN KEY(workspace_id,project_id) REFERENCES agentos.projects(workspace_id,id),
 FOREIGN KEY(workspace_id,evidence_id) REFERENCES agentos.graph_nodes(workspace_id,id),
 FOREIGN KEY(workspace_id,source_position) REFERENCES agentos.journal(workspace_id,position));
CREATE INDEX admission_holds_page ON agentos.admission_holds(workspace_id,project_id,kind,source_id);
ALTER TABLE agentos.admission_holds ENABLE ROW LEVEL SECURITY;
ALTER TABLE agentos.admission_holds FORCE ROW LEVEL SECURITY;
CREATE POLICY scope ON agentos.admission_holds FOR SELECT USING (
 workspace_id=nullif(current_setting('agentos.workspace_id',true),'')::uuid
 AND project_id IN (SELECT id FROM agentos.projects WHERE workspace_id=admission_holds.workspace_id));
"""
DIGEST = hashlib.sha256((DDL + "admission-import-holds-read-only.v1").encode()).hexdigest()


def install(conn, runtime_role):
    from psycopg import sql

    conn.execute(DDL)
    owner = conn.execute("SELECT pg_get_userbyid(nspowner) FROM pg_namespace WHERE nspname='agentos'").fetchone()[0]
    conn.execute(sql.SQL("CREATE POLICY administration ON agentos.admission_holds TO {} USING(true) WITH CHECK(true)").format(sql.Identifier(owner)))
    conn.execute(sql.SQL("GRANT SELECT ON agentos.admission_holds TO {}").format(sql.Identifier(runtime_role)))
    conn.execute("INSERT INTO agentos.schema_versions VALUES(12,%s)", (DIGEST,))
