"""Version 27: private scoped APNs registrations and sanitized delivery summaries."""

import hashlib

DDL = """
CREATE TABLE agentos.push_registrations(
 workspace_id uuid NOT NULL, project_id uuid NOT NULL, principal_id uuid NOT NULL, id uuid NOT NULL,
 device_id text NOT NULL, bundle_id text NOT NULL, environment text NOT NULL CHECK(environment IN ('sandbox','production')),
 token text, token_fingerprint text NOT NULL CHECK(token_fingerprint ~ '^[0-9a-f]{64}$'),
 graph_event_id text NOT NULL, registered_at text NOT NULL,
 epoch bigint NOT NULL CHECK(epoch>=0), version bigint NOT NULL CHECK(version>=0),
 removed boolean NOT NULL DEFAULT false, source_position bigint NOT NULL,
 PRIMARY KEY(workspace_id,id), UNIQUE(workspace_id,project_id,principal_id,device_id,bundle_id,environment),
 CHECK((removed AND token IS NULL) OR (NOT removed AND token ~ '^[0-9a-f]+$'
   AND length(token) BETWEEN 64 AND 512 AND length(token)%2=0 AND token IS NOT NULL)),
 CHECK(removed OR token_fingerprint=encode(sha256(decode(token,'hex')),'hex')),
 FOREIGN KEY(workspace_id,project_id,graph_event_id) REFERENCES agentos.graph_nodes(workspace_id,project_id,id),
 FOREIGN KEY(workspace_id,principal_id) REFERENCES agentos.principals(workspace_id,id),
 FOREIGN KEY(workspace_id,source_position) REFERENCES agentos.journal(workspace_id,position));
CREATE UNIQUE INDEX push_current_token ON agentos.push_registrations(workspace_id,project_id,principal_id,token_fingerprint) WHERE NOT removed;
CREATE TABLE agentos.push_summaries(
 workspace_id uuid NOT NULL, project_id uuid NOT NULL, principal_id uuid NOT NULL,
 summary jsonb NOT NULL, recorded_at text NOT NULL, version bigint NOT NULL CHECK(version>=0),
 source_position bigint NOT NULL, PRIMARY KEY(workspace_id,project_id,principal_id),
 FOREIGN KEY(workspace_id,project_id) REFERENCES agentos.projects(workspace_id,id),
 FOREIGN KEY(workspace_id,principal_id) REFERENCES agentos.principals(workspace_id,id),
 FOREIGN KEY(workspace_id,source_position) REFERENCES agentos.journal(workspace_id,position));
"""
DIGEST = hashlib.sha256((DDL + "principal-private-runtime-policies.v1").encode()).hexdigest()


def install(conn, runtime_role):
    from psycopg import sql
    conn.execute(DDL)
    owner = conn.execute("SELECT pg_get_userbyid(nspowner) FROM pg_namespace WHERE nspname='agentos'").fetchone()[0]
    for table in ('push_registrations', 'push_summaries'):
        target = sql.Identifier('agentos', table)
        conn.execute(sql.SQL('ALTER TABLE {} ENABLE ROW LEVEL SECURITY').format(target))
        conn.execute(sql.SQL('ALTER TABLE {} FORCE ROW LEVEL SECURITY').format(target))
        conn.execute(sql.SQL("CREATE POLICY scope ON {} USING ("
            "workspace_id=nullif(current_setting('agentos.workspace_id',true),'')::uuid "
            "AND principal_id=nullif(current_setting('agentos.principal_id',true),'')::uuid "
            "AND project_id IN (SELECT id FROM agentos.projects WHERE workspace_id={}.workspace_id)) "
            "WITH CHECK(workspace_id=nullif(current_setting('agentos.workspace_id',true),'')::uuid "
            "AND principal_id=nullif(current_setting('agentos.principal_id',true),'')::uuid "
            "AND EXISTS(SELECT 1 FROM agentos.memberships m WHERE m.workspace_id={}.workspace_id "
            "AND m.project_id={}.project_id AND m.principal_id={}.principal_id AND m.role IN ('writer','owner')))")
            .format(target, sql.Identifier(table), sql.Identifier(table), sql.Identifier(table), sql.Identifier(table)))
        conn.execute(sql.SQL('CREATE POLICY administration ON {} TO {} USING(true) WITH CHECK(true)')
                     .format(target, sql.Identifier(owner)))
        conn.execute(sql.SQL('GRANT SELECT,INSERT,UPDATE ON {} TO {}').format(target, sql.Identifier(runtime_role)))
    conn.execute('INSERT INTO agentos.schema_versions VALUES(27,%s)', (DIGEST,))
