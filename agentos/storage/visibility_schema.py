"""Version 16: a boolean coverage check without exposing hidden project data."""

import hashlib

DDL = """
CREATE FUNCTION agentos.workspace_visibility_complete() RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,agentos AS $$
DECLARE
 w uuid := nullif(current_setting('agentos.workspace_id',true),'')::uuid;
 p uuid := nullif(current_setting('agentos.principal_id',true),'')::uuid;
BEGIN
 PERFORM agentos.require_access(NULL,false);
 RETURN NOT EXISTS (
  SELECT 1 FROM agentos.projects project WHERE project.workspace_id=w
  AND NOT EXISTS (SELECT 1 FROM agentos.memberships m
   WHERE m.workspace_id=w AND m.project_id=project.id AND m.principal_id=p));
END $$;
REVOKE ALL ON FUNCTION agentos.workspace_visibility_complete() FROM PUBLIC;
"""
DIGEST = hashlib.sha256((DDL + "runtime-coverage-check.v1").encode()).hexdigest()


def install(conn, runtime_role):
    from psycopg import sql

    conn.execute(DDL)
    conn.execute(sql.SQL("GRANT EXECUTE ON FUNCTION agentos.workspace_visibility_complete() TO {}").format(sql.Identifier(runtime_role)))
    conn.execute("INSERT INTO agentos.schema_versions VALUES(16,%s)", (DIGEST,))
