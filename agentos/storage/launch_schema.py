"""Version 14: durable launch identities, held after restore until reconciliation."""

import hashlib

DDL = """
CREATE TABLE agentos.launch_reservations(
 workspace_id uuid NOT NULL, project_id uuid NOT NULL, host_id uuid NOT NULL,
 reservation_id text NOT NULL, mission_id text NOT NULL, workflow_version bigint NOT NULL CHECK(workflow_version>=0),
 owner text NOT NULL, run_id text NOT NULL, epoch bigint NOT NULL CHECK(epoch>=0),
 status text NOT NULL CHECK(status IN ('reserved','resolved','reconciliation_required')),
 version bigint NOT NULL CHECK(version>=0), created_at timestamptz NOT NULL, resolved_at timestamptz,
 source_position bigint NOT NULL,
 PRIMARY KEY(workspace_id,reservation_id), UNIQUE(workspace_id,mission_id,workflow_version),
 UNIQUE(workspace_id,run_id),
 FOREIGN KEY(workspace_id,project_id,mission_id) REFERENCES agentos.graph_nodes(workspace_id,project_id,id),
 FOREIGN KEY(workspace_id,host_id) REFERENCES agentos.hosts(workspace_id,id),
 FOREIGN KEY(workspace_id,source_position) REFERENCES agentos.journal(workspace_id,position));
CREATE INDEX launch_reservations_project ON agentos.launch_reservations(workspace_id,project_id,status,reservation_id);
ALTER TABLE agentos.launch_reservations ENABLE ROW LEVEL SECURITY;
ALTER TABLE agentos.launch_reservations FORCE ROW LEVEL SECURITY;
CREATE POLICY scope ON agentos.launch_reservations USING (
 workspace_id=nullif(current_setting('agentos.workspace_id',true),'')::uuid
 AND project_id IN (SELECT id FROM agentos.projects WHERE workspace_id=launch_reservations.workspace_id)
) WITH CHECK (
 workspace_id=nullif(current_setting('agentos.workspace_id',true),'')::uuid
 AND EXISTS(SELECT 1 FROM agentos.memberships m JOIN agentos.principals p
 ON p.workspace_id=m.workspace_id AND p.id=m.principal_id
 WHERE m.workspace_id=launch_reservations.workspace_id AND m.project_id=launch_reservations.project_id
 AND m.principal_id=nullif(current_setting('agentos.principal_id',true),'')::uuid
 AND NOT p.revoked AND m.role IN ('writer','owner')));
"""
DIGEST = hashlib.sha256((DDL + "launch-reservation-owner-runtime-grants.v1").encode()).hexdigest()


def install(conn, runtime_role):
    from psycopg import sql

    conn.execute(DDL)
    owner = conn.execute("SELECT pg_get_userbyid(nspowner) FROM pg_namespace WHERE nspname='agentos'").fetchone()[0]
    conn.execute(sql.SQL("CREATE POLICY administration ON agentos.launch_reservations TO {} USING(true) WITH CHECK(true)").format(sql.Identifier(owner)))
    conn.execute(sql.SQL("GRANT SELECT,INSERT,UPDATE ON agentos.launch_reservations TO {}").format(sql.Identifier(runtime_role)))
    conn.execute("INSERT INTO agentos.schema_versions VALUES(14,%s)", (DIGEST,))
