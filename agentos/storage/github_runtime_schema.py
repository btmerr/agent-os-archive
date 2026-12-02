"""Version 28: scoped authenticated deliveries and current provider bindings."""

import hashlib

DDL = """
CREATE TABLE agentos.github_deliveries(
 workspace_id uuid NOT NULL, project_id uuid NOT NULL, delivery_id text NOT NULL,
 event_id text NOT NULL, payload_ref jsonb NOT NULL, source_position bigint NOT NULL,
 PRIMARY KEY(workspace_id,project_id,delivery_id),
 FOREIGN KEY(workspace_id,project_id,event_id) REFERENCES agentos.graph_nodes(workspace_id,project_id,id),
 FOREIGN KEY(workspace_id,source_position) REFERENCES agentos.journal(workspace_id,position));
CREATE TABLE agentos.github_bindings(
 workspace_id uuid NOT NULL, project_id uuid NOT NULL, repository_id bigint NOT NULL,
 installation_id bigint NOT NULL, full_name text NOT NULL, active boolean NOT NULL,
 delivery_id text NOT NULL, epoch bigint NOT NULL, version bigint NOT NULL,
 source_position bigint NOT NULL, PRIMARY KEY(workspace_id,project_id),
 CHECK(repository_id>0 AND installation_id>0 AND epoch>=0 AND version>=0),
 FOREIGN KEY(workspace_id,project_id,delivery_id) REFERENCES agentos.github_deliveries(workspace_id,project_id,delivery_id),
 FOREIGN KEY(workspace_id,source_position) REFERENCES agentos.journal(workspace_id,position));
"""
DIGEST = hashlib.sha256((DDL + 'project-writer-and-owner-policies.v1').encode()).hexdigest()


def install(conn, runtime_role):
    from psycopg import sql
    conn.execute(DDL)
    owner = conn.execute("SELECT pg_get_userbyid(nspowner) FROM pg_namespace WHERE nspname='agentos'").fetchone()[0]
    for table in ('github_deliveries', 'github_bindings'):
        target = sql.Identifier('agentos', table)
        conn.execute(sql.SQL('ALTER TABLE {} ENABLE ROW LEVEL SECURITY').format(target))
        conn.execute(sql.SQL('ALTER TABLE {} FORCE ROW LEVEL SECURITY').format(target))
        conn.execute(sql.SQL("CREATE POLICY scope ON {} USING ("
            "workspace_id=nullif(current_setting('agentos.workspace_id',true),'')::uuid "
            "AND project_id IN (SELECT id FROM agentos.projects WHERE workspace_id={}.workspace_id)) "
            "WITH CHECK(workspace_id=nullif(current_setting('agentos.workspace_id',true),'')::uuid "
            "AND EXISTS(SELECT 1 FROM agentos.memberships m WHERE m.workspace_id={}.workspace_id "
            "AND m.project_id={}.project_id AND m.principal_id=nullif(current_setting('agentos.principal_id',true),'')::uuid "
            "AND m.role IN ('writer','owner')))")
            .format(target, sql.Identifier(table), sql.Identifier(table), sql.Identifier(table)))
        conn.execute(sql.SQL('CREATE POLICY administration ON {} TO {} USING(true) WITH CHECK(true)')
                     .format(target, sql.Identifier(owner)))
        permissions = 'SELECT,INSERT' if table == 'github_deliveries' else 'SELECT,INSERT,UPDATE'
        conn.execute(sql.SQL('GRANT {} ON {} TO {}').format(sql.SQL(permissions), target, sql.Identifier(runtime_role)))
    conn.execute('INSERT INTO agentos.schema_versions VALUES(28,%s)', (DIGEST,))
