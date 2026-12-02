"""Version 20: current delivery intents for bounded repository admission."""

import hashlib

DDL = """
CREATE TABLE agentos.delivery_attempt_heads(
 workspace_id uuid NOT NULL, project_id uuid NOT NULL, mission_id text NOT NULL,
 run_id text NOT NULL, pr_id text NOT NULL, attempt_id uuid NOT NULL,
 phase text NOT NULL CHECK(phase IN ('reserved','issued','aborted','merged','closed')),
 version bigint NOT NULL CHECK(version>=0), source_position bigint NOT NULL,
 PRIMARY KEY(workspace_id,mission_id),
 FOREIGN KEY(workspace_id,project_id,mission_id) REFERENCES agentos.graph_nodes(workspace_id,project_id,id),
 FOREIGN KEY(workspace_id,project_id,run_id) REFERENCES agentos.graph_nodes(workspace_id,project_id,id),
 FOREIGN KEY(workspace_id,project_id,pr_id) REFERENCES agentos.graph_nodes(workspace_id,project_id,id),
 FOREIGN KEY(workspace_id,source_position) REFERENCES agentos.journal(workspace_id,position));
CREATE INDEX delivery_project_held ON agentos.delivery_attempt_heads(workspace_id,project_id,mission_id)
 WHERE phase IN ('reserved','issued');
ALTER TABLE agentos.delivery_attempt_heads ENABLE ROW LEVEL SECURITY;
ALTER TABLE agentos.delivery_attempt_heads FORCE ROW LEVEL SECURITY;
CREATE POLICY scope ON agentos.delivery_attempt_heads USING (
 workspace_id=nullif(current_setting('agentos.workspace_id',true),'')::uuid
 AND project_id IN (SELECT id FROM agentos.projects WHERE workspace_id=delivery_attempt_heads.workspace_id)
) WITH CHECK (
 workspace_id=nullif(current_setting('agentos.workspace_id',true),'')::uuid
 AND EXISTS(SELECT 1 FROM agentos.memberships m JOIN agentos.principals p
 ON p.workspace_id=m.workspace_id AND p.id=m.principal_id
 WHERE m.workspace_id=delivery_attempt_heads.workspace_id AND m.project_id=delivery_attempt_heads.project_id
 AND m.principal_id=nullif(current_setting('agentos.principal_id',true),'')::uuid
 AND NOT p.revoked AND m.role IN ('writer','owner')));
"""
DIGEST = hashlib.sha256((DDL + "delivery-heads-journal-backfill.v1").encode()).hexdigest()


def install(conn, runtime_role):
    from psycopg import sql

    conn.execute(DDL)
    owner = conn.execute("SELECT pg_get_userbyid(nspowner) FROM pg_namespace WHERE nspname='agentos'").fetchone()[0]
    conn.execute(sql.SQL("CREATE POLICY administration ON agentos.delivery_attempt_heads TO {} USING(true) WITH CHECK(true)").format(sql.Identifier(owner)))
    # Preserve every latest claim, including competing historical claims. An
    # old issued call cannot be erased to make the new admission index unique.
    conn.execute("INSERT INTO agentos.delivery_attempt_heads "
        "SELECT workspace_id,project_id,body->'payload'->>'mission_id',body->'payload'->>'run_id',"
        "body->'payload'->>'pr_id',(body->'payload'->>'attempt_id')::uuid,body->'payload'->>'phase',version,position "
        "FROM (SELECT DISTINCT ON(workspace_id,project_id,stream) workspace_id,project_id,stream,"
        "convert_from(body,'UTF8')::jsonb AS body,version,position FROM agentos.journal "
        "WHERE kind='delivery.attempt_changed' ORDER BY workspace_id,project_id,stream,version DESC) AS latest")
    conn.execute(sql.SQL("GRANT SELECT,INSERT,UPDATE ON agentos.delivery_attempt_heads TO {}").format(sql.Identifier(runtime_role)))
    conn.execute("INSERT INTO agentos.schema_versions VALUES(20,%s)", (DIGEST,))
