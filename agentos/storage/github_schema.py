"""Version 10: retained provider bindings and webhook deduplication evidence."""

import hashlib


DDL = """
CREATE TABLE agentos.github_webhook_deliveries(
 workspace_id uuid NOT NULL, project_id uuid NOT NULL, delivery_id text NOT NULL,
 event text NOT NULL, action text, installation_id bigint, repository_id bigint,
 repository_full_name text, graph_event_id text NOT NULL, received_at text NOT NULL,
 source_position bigint NOT NULL,
 PRIMARY KEY(workspace_id,delivery_id), UNIQUE(workspace_id,graph_event_id),
 FOREIGN KEY(workspace_id,project_id) REFERENCES agentos.projects(workspace_id,id),
 FOREIGN KEY(workspace_id,graph_event_id) REFERENCES agentos.graph_nodes(workspace_id,id),
 FOREIGN KEY(workspace_id,source_position) REFERENCES agentos.journal(workspace_id,position));
CREATE TABLE agentos.github_repository_links(
 workspace_id uuid NOT NULL, project_id uuid NOT NULL, repository_id bigint NOT NULL,
 full_name text NOT NULL, installation_id bigint NOT NULL,
 recorded_active integer NOT NULL CHECK(recorded_active IN (0,1)), delivery_id text NOT NULL,
 status text NOT NULL CHECK(status='reconciliation_required'), source_position bigint NOT NULL,
 PRIMARY KEY(workspace_id,repository_id),
 FOREIGN KEY(workspace_id,project_id) REFERENCES agentos.projects(workspace_id,id),
 FOREIGN KEY(workspace_id,delivery_id) REFERENCES agentos.github_webhook_deliveries(workspace_id,delivery_id),
 FOREIGN KEY(workspace_id,source_position) REFERENCES agentos.journal(workspace_id,position));
CREATE INDEX github_repository_project ON agentos.github_repository_links(workspace_id,project_id,repository_id);
"""
DIGEST = hashlib.sha256((DDL + "provider-ledger-owner-import-project-read.v1").encode()).hexdigest()


def install(conn, runtime_role):
    from psycopg import sql

    conn.execute(DDL)
    owner = conn.execute("SELECT pg_get_userbyid(nspowner) FROM pg_namespace WHERE nspname='agentos'").fetchone()[0]
    for table in ("github_webhook_deliveries", "github_repository_links"):
        name = sql.Identifier("agentos", table)
        conn.execute(sql.SQL("ALTER TABLE {} ENABLE ROW LEVEL SECURITY").format(name))
        conn.execute(sql.SQL("ALTER TABLE {} FORCE ROW LEVEL SECURITY").format(name))
        conn.execute(sql.SQL("CREATE POLICY administration ON {} TO {} USING(true) WITH CHECK(true)").format(name, sql.Identifier(owner)))
        conn.execute(sql.SQL("CREATE POLICY scope ON {} FOR SELECT USING (workspace_id=nullif(current_setting('agentos.workspace_id',true),'')::uuid "
                            "AND project_id IN (SELECT id FROM agentos.projects WHERE workspace_id={}.workspace_id))").format(name, sql.Identifier(table)))
        conn.execute(sql.SQL("GRANT SELECT ON {} TO {}").format(name, sql.Identifier(runtime_role)))
    conn.execute("INSERT INTO agentos.schema_versions VALUES(10,%s)", (DIGEST,))
