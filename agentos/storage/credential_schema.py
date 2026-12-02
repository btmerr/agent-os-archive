"""Version 21: private credential preservation without activating any bearer."""

import hashlib

DDL = """
CREATE TABLE agentos.credential_history(
 workspace_id uuid NOT NULL, legacy_principal_id text NOT NULL, principal_id uuid NOT NULL,
 archive jsonb NOT NULL, source_position bigint NOT NULL,
 activated boolean NOT NULL DEFAULT false CHECK(NOT activated),
 PRIMARY KEY(workspace_id,legacy_principal_id), UNIQUE(workspace_id,principal_id),
 UNIQUE(workspace_id,source_position),
 FOREIGN KEY(workspace_id,principal_id) REFERENCES agentos.principals(workspace_id,id),
 FOREIGN KEY(workspace_id,source_position) REFERENCES agentos.journal(workspace_id,position));
ALTER TABLE agentos.credential_history ENABLE ROW LEVEL SECURITY;
ALTER TABLE agentos.credential_history FORCE ROW LEVEL SECURITY;
"""
DIGEST = hashlib.sha256((DDL + "no-runtime-grants-or-journal-visibility.v1").encode()).hexdigest()


def install(conn, runtime_role):
    from psycopg import sql

    conn.execute(DDL)
    owner = conn.execute("SELECT pg_get_userbyid(nspowner) FROM pg_namespace WHERE nspname='agentos'").fetchone()[0]
    conn.execute(sql.SQL("CREATE POLICY administration ON agentos.credential_history TO {} USING(true) WITH CHECK(true)")
                 .format(sql.Identifier(owner)))
    conn.execute(sql.SQL("CREATE POLICY credential_visibility ON agentos.journal AS RESTRICTIVE FOR SELECT TO {} "
                         "USING (kind NOT LIKE 'credential.%')").format(sql.Identifier(runtime_role)))
    conn.execute("INSERT INTO agentos.schema_versions VALUES(21,%s)", (DIGEST,))
