"""Version 25: project-owner connector records bound to public graph evidence."""

import hashlib

DDL = """
CREATE TABLE agentos.connector_records(
 workspace_id uuid NOT NULL, project_id uuid NOT NULL,
 kind text NOT NULL CHECK(kind IN ('device','challenge')), key text NOT NULL,
 identity text NOT NULL, evidence_id text NOT NULL, epoch bigint NOT NULL CHECK(epoch>=0),
 version bigint NOT NULL CHECK(version>=0), body jsonb NOT NULL CHECK(jsonb_typeof(body)='object'),
 source_position bigint NOT NULL,
 PRIMARY KEY(workspace_id,project_id,kind,key),
 CHECK(length(identity) BETWEEN 3 AND 128),
 CHECK((kind='device' AND key=identity) OR (kind='challenge' AND key=evidence_id)),
 FOREIGN KEY(workspace_id,project_id,evidence_id) REFERENCES agentos.graph_nodes(workspace_id,project_id,id),
 FOREIGN KEY(workspace_id,source_position) REFERENCES agentos.journal(workspace_id,position));
CREATE INDEX connector_pending ON agentos.connector_records(workspace_id,project_id,identity,key)
 WHERE kind='challenge' AND body->>'consumed_at' IS NULL;
CREATE UNIQUE INDEX connector_one_pending ON agentos.connector_records(workspace_id,project_id,identity)
 WHERE kind='challenge' AND body->>'consumed_at' IS NULL;
ALTER TABLE agentos.connector_records ENABLE ROW LEVEL SECURITY;
ALTER TABLE agentos.connector_records FORCE ROW LEVEL SECURITY;
CREATE POLICY scope ON agentos.connector_records USING (
 workspace_id=nullif(current_setting('agentos.workspace_id',true),'')::uuid
 AND project_id IN (SELECT id FROM agentos.projects WHERE workspace_id=connector_records.workspace_id)
) WITH CHECK (
 workspace_id=nullif(current_setting('agentos.workspace_id',true),'')::uuid
 AND EXISTS(SELECT 1 FROM agentos.memberships m JOIN agentos.principals p
 ON p.workspace_id=m.workspace_id AND p.id=m.principal_id
 WHERE m.workspace_id=connector_records.workspace_id AND m.project_id=connector_records.project_id
 AND m.principal_id=nullif(current_setting('agentos.principal_id',true),'')::uuid
 AND NOT p.revoked AND m.role='owner'));
"""
DIGEST = hashlib.sha256((DDL + "connector-owner-runtime-grants.v1").encode()).hexdigest()


def install(conn, runtime_role):
    from psycopg import sql
    conn.execute(DDL)
    owner = conn.execute("SELECT pg_get_userbyid(nspowner) FROM pg_namespace WHERE nspname='agentos'").fetchone()[0]
    conn.execute(sql.SQL("CREATE POLICY administration ON agentos.connector_records TO {} USING(true) WITH CHECK(true)")
                 .format(sql.Identifier(owner)))
    conn.execute(sql.SQL("GRANT SELECT,INSERT,UPDATE ON agentos.connector_records TO {}").format(sql.Identifier(runtime_role)))
    conn.execute("INSERT INTO agentos.schema_versions VALUES(25,%s)", (DIGEST,))
