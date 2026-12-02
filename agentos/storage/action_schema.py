"""Version 26: owner-scoped, single-use notification action reservations."""

import hashlib

DDL = """
CREATE TABLE agentos.notification_actions(
 workspace_id uuid NOT NULL, project_id uuid NOT NULL, principal_id uuid NOT NULL,
 id uuid NOT NULL, nonce_digest text NOT NULL CHECK(nonce_digest ~ '^[0-9a-f]{64}$'),
 decision_id text NOT NULL, decision_digest text NOT NULL, choice text NOT NULL,
 channel text NOT NULL, issued_at double precision NOT NULL, expires_at double precision NOT NULL,
 epoch bigint NOT NULL CHECK(epoch>=0), version bigint NOT NULL CHECK(version>=0),
 state text NOT NULL CHECK(state IN ('pending','reserved','consumed','expired','rejected','ambiguous')),
 claim_token uuid, consumed_at double precision, outcome text, source_position bigint NOT NULL,
 PRIMARY KEY(workspace_id,id), UNIQUE(nonce_digest),
 CHECK(expires_at>issued_at AND expires_at-issued_at<=900),
 CHECK(issued_at>0 AND expires_at<'Infinity'::double precision),
 CHECK((state='reserved')=(claim_token IS NOT NULL)),
 FOREIGN KEY(workspace_id,project_id,decision_id) REFERENCES agentos.graph_nodes(workspace_id,project_id,id),
 FOREIGN KEY(workspace_id,principal_id) REFERENCES agentos.principals(workspace_id,id),
 FOREIGN KEY(workspace_id,source_position) REFERENCES agentos.journal(workspace_id,position));
ALTER TABLE agentos.notification_actions ENABLE ROW LEVEL SECURITY;
ALTER TABLE agentos.notification_actions FORCE ROW LEVEL SECURITY;
CREATE POLICY scope ON agentos.notification_actions USING (
 workspace_id=nullif(current_setting('agentos.workspace_id',true),'')::uuid
 AND principal_id=nullif(current_setting('agentos.principal_id',true),'')::uuid
 AND EXISTS(SELECT 1 FROM agentos.memberships m JOIN agentos.principals p
 ON p.workspace_id=m.workspace_id AND p.id=m.principal_id
 WHERE m.workspace_id=notification_actions.workspace_id AND m.project_id=notification_actions.project_id
 AND m.principal_id=notification_actions.principal_id AND NOT p.revoked AND m.role='owner'));
"""
DIGEST = hashlib.sha256((DDL + "owner-only-runtime-grants.v1").encode()).hexdigest()


def install(conn, runtime_role):
    from psycopg import sql
    conn.execute(DDL)
    owner = conn.execute("SELECT pg_get_userbyid(nspowner) FROM pg_namespace WHERE nspname='agentos'").fetchone()[0]
    conn.execute(sql.SQL("CREATE POLICY administration ON agentos.notification_actions TO {} USING(true) WITH CHECK(true)")
                 .format(sql.Identifier(owner)))
    conn.execute(sql.SQL("GRANT SELECT,INSERT,UPDATE ON agentos.notification_actions TO {}").format(sql.Identifier(runtime_role)))
    conn.execute("INSERT INTO agentos.schema_versions VALUES(26,%s)", (DIGEST,))
