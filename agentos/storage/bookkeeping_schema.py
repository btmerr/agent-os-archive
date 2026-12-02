"""Version 19: retained graph-wide operational bookkeeping, never live state."""

import hashlib

DDL = """
CREATE TABLE agentos.bookkeeping_history(
 workspace_id uuid NOT NULL, project_id uuid NOT NULL, kind text NOT NULL,
 source_key text NOT NULL, body jsonb NOT NULL,
 observation_scope text NOT NULL CHECK(observation_scope='legacy_graph_wide'),
 evidence_only boolean NOT NULL CHECK(evidence_only), source_position bigint NOT NULL,
 PRIMARY KEY(workspace_id,kind,source_key), UNIQUE(workspace_id,source_position),
 CHECK(kind IN ('counter','queue_groom')),
 FOREIGN KEY(workspace_id,project_id) REFERENCES agentos.projects(workspace_id,id),
 FOREIGN KEY(workspace_id,source_position) REFERENCES agentos.journal(workspace_id,position));
ALTER TABLE agentos.bookkeeping_history ENABLE ROW LEVEL SECURITY;
ALTER TABLE agentos.bookkeeping_history FORCE ROW LEVEL SECURITY;
CREATE POLICY scope ON agentos.bookkeeping_history FOR SELECT USING (
 workspace_id=nullif(current_setting('agentos.workspace_id',true),'')::uuid
 AND agentos.workspace_visibility_complete()
 AND project_id IN (SELECT id FROM agentos.projects WHERE workspace_id=bookkeeping_history.workspace_id));
"""
JOURNAL_VISIBILITY = "kind NOT LIKE 'bookkeeping.%' OR agentos.workspace_visibility_complete()"
DIGEST = hashlib.sha256((DDL + JOURNAL_VISIBILITY + "global-bookkeeping-evidence-only.v2").encode()).hexdigest()


def install(conn, runtime_role):
    from psycopg import sql

    conn.execute(DDL)
    owner = conn.execute("SELECT pg_get_userbyid(nspowner) FROM pg_namespace WHERE nspname='agentos'").fetchone()[0]
    table = sql.Identifier("agentos", "bookkeeping_history")
    conn.execute(sql.SQL("CREATE POLICY administration ON {} TO {} USING(true) WITH CHECK(true)").format(table, sql.Identifier(owner)))
    conn.execute(sql.SQL("GRANT SELECT ON {} TO {}").format(table, sql.Identifier(runtime_role)))
    conn.execute(sql.SQL("CREATE POLICY bookkeeping_visibility ON agentos.journal AS RESTRICTIVE "
                         "FOR SELECT TO {} USING ({})").format(sql.Identifier(runtime_role), sql.SQL(JOURNAL_VISIBILITY)))
    conn.execute("INSERT INTO agentos.schema_versions VALUES(19,%s)", (DIGEST,))
