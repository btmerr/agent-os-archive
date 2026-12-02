"""Version 13: host-bound process records and project recovery fences."""

import hashlib


DDL = """
CREATE TABLE agentos.process_registry_fences(
 workspace_id uuid NOT NULL, project_id uuid NOT NULL,
 epoch bigint NOT NULL CHECK(epoch>0), source_position bigint NOT NULL,
 PRIMARY KEY(workspace_id,project_id),
 FOREIGN KEY(workspace_id,project_id) REFERENCES agentos.projects(workspace_id,id),
 FOREIGN KEY(workspace_id,source_position) REFERENCES agentos.journal(workspace_id,position));
CREATE TABLE agentos.process_registry(
 workspace_id uuid NOT NULL, project_id uuid NOT NULL, host_id uuid NOT NULL,
 run_node_id text NOT NULL, supervisor_pid integer NOT NULL CHECK(supervisor_pid>0), run_dir text NOT NULL,
 status text NOT NULL CHECK(status IN ('running','finished','stopped','lost','orphaned','reconciliation_required')),
 epoch bigint NOT NULL CHECK(epoch>=0), version bigint NOT NULL CHECK(version>=0),
 created_at timestamptz NOT NULL, updated_at timestamptz NOT NULL,
 idle_sample jsonb, source_position bigint NOT NULL,
 PRIMARY KEY(workspace_id,run_node_id),
 FOREIGN KEY(workspace_id,project_id,run_node_id) REFERENCES agentos.graph_nodes(workspace_id,project_id,id),
 FOREIGN KEY(workspace_id,host_id) REFERENCES agentos.hosts(workspace_id,id),
 FOREIGN KEY(workspace_id,source_position) REFERENCES agentos.journal(workspace_id,position));
CREATE INDEX process_registry_active ON agentos.process_registry(workspace_id,project_id,host_id,status,run_node_id);
"""
for _table in ("process_registry_fences", "process_registry"):
    DDL += f"""
ALTER TABLE agentos.{_table} ENABLE ROW LEVEL SECURITY;
ALTER TABLE agentos.{_table} FORCE ROW LEVEL SECURITY;
CREATE POLICY scope ON agentos.{_table} USING (
 workspace_id=nullif(current_setting('agentos.workspace_id',true),'')::uuid
 AND project_id IN (SELECT id FROM agentos.projects WHERE workspace_id={_table}.workspace_id)
) WITH CHECK (
 workspace_id=nullif(current_setting('agentos.workspace_id',true),'')::uuid
 AND EXISTS(SELECT 1 FROM agentos.memberships m JOIN agentos.principals p
 ON p.workspace_id=m.workspace_id AND p.id=m.principal_id
 WHERE m.workspace_id={_table}.workspace_id AND m.project_id={_table}.project_id
 AND m.principal_id=nullif(current_setting('agentos.principal_id',true),'')::uuid
 AND NOT p.revoked AND m.role IN ('writer','owner')));
"""
DIGEST = hashlib.sha256((DDL + "host-bound-process-records-and-recovery-fences.v1").encode()).hexdigest()


def install(conn, runtime_role):
    from psycopg import sql

    conn.execute(DDL)
    owner = conn.execute("SELECT pg_get_userbyid(nspowner) FROM pg_namespace WHERE nspname='agentos'").fetchone()[0]
    for table in ("process_registry_fences", "process_registry"):
        name = sql.Identifier("agentos", table)
        conn.execute(sql.SQL("CREATE POLICY administration ON {} TO {} USING(true) WITH CHECK(true)").format(name, sql.Identifier(owner)))
        conn.execute(sql.SQL("GRANT SELECT,INSERT,UPDATE ON {} TO {}").format(name, sql.Identifier(runtime_role)))
    conn.execute("INSERT INTO agentos.schema_versions VALUES(13,%s)", (DIGEST,))
