"""Version 17: fenced capacity claims bound to native launch reservations."""

import hashlib

DDL = """
CREATE TABLE agentos.capacity_claims(
 workspace_id uuid NOT NULL, project_id uuid NOT NULL, reservation_id text NOT NULL,
 mission_id text NOT NULL, host_id uuid NOT NULL, principal_id uuid NOT NULL,
 engine_id text NOT NULL, writable_paths jsonb NOT NULL,
 engine_cap integer NOT NULL CHECK(engine_cap>0), repository_cap integer NOT NULL CHECK(repository_cap>0),
 token uuid, lease_until timestamptz, epoch bigint NOT NULL,
 status text NOT NULL CHECK(status IN ('reserved','dispatched','released','reconciliation_required')),
 version bigint NOT NULL CHECK(version>=0), created_at timestamptz NOT NULL,
 source_position bigint NOT NULL,
 PRIMARY KEY(workspace_id,reservation_id),
 FOREIGN KEY(workspace_id,reservation_id) REFERENCES agentos.launch_reservations(workspace_id,reservation_id),
 FOREIGN KEY(workspace_id,project_id,mission_id) REFERENCES agentos.graph_nodes(workspace_id,project_id,id),
 FOREIGN KEY(workspace_id,host_id) REFERENCES agentos.hosts(workspace_id,id),
 FOREIGN KEY(workspace_id,principal_id) REFERENCES agentos.principals(workspace_id,id),
 FOREIGN KEY(workspace_id,source_position) REFERENCES agentos.journal(workspace_id,position),
 CHECK ((status IN ('reserved','dispatched'))=(token IS NOT NULL AND lease_until IS NOT NULL)));
CREATE UNIQUE INDEX capacity_mission_held ON agentos.capacity_claims(workspace_id,mission_id)
 WHERE status<>'released';
CREATE INDEX capacity_slot ON agentos.capacity_claims(workspace_id,host_id,engine_id)
 WHERE status<>'released';
ALTER TABLE agentos.capacity_claims ENABLE ROW LEVEL SECURITY;
ALTER TABLE agentos.capacity_claims FORCE ROW LEVEL SECURITY;
CREATE POLICY scope ON agentos.capacity_claims USING (
 workspace_id=nullif(current_setting('agentos.workspace_id',true),'')::uuid
 AND project_id IN (SELECT id FROM agentos.projects WHERE workspace_id=capacity_claims.workspace_id)
) WITH CHECK (
 workspace_id=nullif(current_setting('agentos.workspace_id',true),'')::uuid
 AND EXISTS(SELECT 1 FROM agentos.memberships m JOIN agentos.principals p
 ON p.workspace_id=m.workspace_id AND p.id=m.principal_id
 WHERE m.workspace_id=capacity_claims.workspace_id AND m.project_id=capacity_claims.project_id
 AND m.principal_id=nullif(current_setting('agentos.principal_id',true),'')::uuid
 AND NOT p.revoked AND m.role IN ('writer','owner')));
"""
DIGEST = hashlib.sha256((DDL + "capacity-owner-runtime-grants.v1").encode()).hexdigest()


def install(conn, runtime_role):
    from psycopg import sql

    conn.execute(DDL)
    owner = conn.execute("SELECT pg_get_userbyid(nspowner) FROM pg_namespace WHERE nspname='agentos'").fetchone()[0]
    conn.execute(sql.SQL("CREATE POLICY administration ON agentos.capacity_claims TO {} USING(true) WITH CHECK(true)").format(sql.Identifier(owner)))
    conn.execute(sql.SQL("GRANT SELECT,INSERT,UPDATE ON agentos.capacity_claims TO {}").format(sql.Identifier(runtime_role)))
    conn.execute("INSERT INTO agentos.schema_versions VALUES(17,%s)", (DIGEST,))
