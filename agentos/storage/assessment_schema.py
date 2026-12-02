"""Version 15: native admission assessment state and immutable evidence pointers."""

import hashlib

DDL = """
CREATE TABLE agentos.admission_assessments(
 workspace_id uuid NOT NULL, project_id uuid NOT NULL, mission_id text NOT NULL,
 ready_since jsonb NOT NULL, fingerprint text NOT NULL, evidence_id text NOT NULL,
 version bigint NOT NULL CHECK(version>=0), source_position bigint NOT NULL,
 PRIMARY KEY(workspace_id,mission_id),
 FOREIGN KEY(workspace_id,project_id,mission_id) REFERENCES agentos.graph_nodes(workspace_id,project_id,id),
 FOREIGN KEY(workspace_id,project_id,evidence_id) REFERENCES agentos.graph_nodes(workspace_id,project_id,id),
 FOREIGN KEY(workspace_id,source_position) REFERENCES agentos.journal(workspace_id,position));
ALTER TABLE agentos.admission_assessments ENABLE ROW LEVEL SECURITY;
ALTER TABLE agentos.admission_assessments FORCE ROW LEVEL SECURITY;
CREATE POLICY scope ON agentos.admission_assessments USING (
 workspace_id=nullif(current_setting('agentos.workspace_id',true),'')::uuid
 AND project_id IN (SELECT id FROM agentos.projects WHERE workspace_id=admission_assessments.workspace_id)
) WITH CHECK (
 workspace_id=nullif(current_setting('agentos.workspace_id',true),'')::uuid
 AND EXISTS(SELECT 1 FROM agentos.memberships m JOIN agentos.principals p
 ON p.workspace_id=m.workspace_id AND p.id=m.principal_id
 WHERE m.workspace_id=admission_assessments.workspace_id AND m.project_id=admission_assessments.project_id
 AND m.principal_id=nullif(current_setting('agentos.principal_id',true),'')::uuid
 AND NOT p.revoked AND m.role IN ('writer','owner')));
"""
DIGEST = hashlib.sha256((DDL + "admission-assessment-runtime-grants.v1").encode()).hexdigest()


def install(conn, runtime_role):
    from psycopg import sql

    conn.execute(DDL)
    owner = conn.execute("SELECT pg_get_userbyid(nspowner) FROM pg_namespace WHERE nspname='agentos'").fetchone()[0]
    conn.execute(sql.SQL("CREATE POLICY administration ON agentos.admission_assessments TO {} USING(true) WITH CHECK(true)").format(sql.Identifier(owner)))
    conn.execute(sql.SQL("GRANT SELECT,INSERT,UPDATE ON agentos.admission_assessments TO {}").format(sql.Identifier(runtime_role)))
    conn.execute("INSERT INTO agentos.schema_versions VALUES(15,%s)", (DIGEST,))
