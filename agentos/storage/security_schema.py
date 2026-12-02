"""Version 22: protected device and action records with activation prohibited."""

import hashlib

DDL = """
CREATE TABLE agentos.security_history(
 workspace_id uuid NOT NULL, source_table text NOT NULL, source_key text NOT NULL,
 archive jsonb NOT NULL, source_position bigint NOT NULL,
 activated boolean NOT NULL DEFAULT false CHECK(NOT activated),
 PRIMARY KEY(workspace_id,source_table,source_key), UNIQUE(workspace_id,source_position),
 CHECK(source_table IN ('notification_action_capabilities','connector_devices',
 'connector_pairing_challenges','push_devices','push_send_state')),
 FOREIGN KEY(workspace_id,source_position) REFERENCES agentos.journal(workspace_id,position));
ALTER TABLE agentos.security_history ENABLE ROW LEVEL SECURITY;
ALTER TABLE agentos.security_history FORCE ROW LEVEL SECURITY;
"""
DIGEST = hashlib.sha256((DDL + "administration-only.v1").encode()).hexdigest()


def install(conn, runtime_role):
    from psycopg import sql

    conn.execute(DDL)
    owner = conn.execute("SELECT pg_get_userbyid(nspowner) FROM pg_namespace WHERE nspname='agentos'").fetchone()[0]
    conn.execute(sql.SQL("CREATE POLICY administration ON agentos.security_history TO {} USING(true) WITH CHECK(true)")
                 .format(sql.Identifier(owner)))
    conn.execute("INSERT INTO agentos.schema_versions VALUES(22,%s)", (DIGEST,))
