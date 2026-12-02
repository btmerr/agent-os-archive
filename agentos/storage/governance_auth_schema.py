"""Explicit v2-to-v3 auth expansion; retain old rows and journal bytes."""

import hashlib

from . import governance_schema as base

VERSION = 3
EXTRA_TABLES = ('auth_settings', 'auth_session_evidence', 'auth_rate_buckets')
TABLES = (*base.TABLES, *EXTRA_TABLES)
DDL = """
CREATE TABLE agentos.auth_settings(
 singleton boolean PRIMARY KEY DEFAULT true CHECK(singleton),
 origin text NOT NULL, rp_id text NOT NULL,
 bootstrap_closed boolean NOT NULL DEFAULT false);
CREATE TABLE agentos.auth_session_evidence(
 session_id uuid PRIMARY KEY REFERENCES agentos.auth_sessions(id),
 recovery_generation uuid NOT NULL, authenticated_at timestamptz,
 credential_id bytea REFERENCES agentos.auth_passkeys(credential_id),
 CHECK((authenticated_at IS NULL)=(credential_id IS NULL)));
CREATE TABLE agentos.auth_rate_buckets(
 bucket integer PRIMARY KEY CHECK(bucket BETWEEN -1 AND 1023),
 window_start timestamptz NOT NULL, attempts integer NOT NULL CHECK(attempts>=1));
"""
DIGEST = hashlib.sha256((base.DIGEST + DDL + 'auth-expansion.v3').encode()).hexdigest()


def install(conn, *, runtime_role, origin, rp_id):
    from psycopg import sql
    from psycopg.rows import dict_row
    from agentos.governance_webauthn import RelyingParty
    from .governance_recovery import verify, control_state
    from .governance_layout import signature
    from .governance_rows import capture
    from .governance_journal import append
    rp = RelyingParty(origin, rp_id)
    with conn.transaction(), conn.cursor(row_factory=dict_row) as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(hashtext('agentos.governance.schema'))")
        row = cursor.execute("SELECT pg_get_userbyid(nspowner) AS owner,pg_has_role(current_user,nspowner,'MEMBER') AS allowed "
                             "FROM pg_namespace WHERE nspname='agentos'").fetchone()
        if not row or not row['allowed']:
            raise ValueError('governance.administration_required')
        role = cursor.execute("SELECT rolsuper,rolbypassrls,pg_has_role(%s,%s,'MEMBER') AS owner "
                              "FROM pg_roles WHERE rolname=%s", (runtime_role,row['owner'],runtime_role)).fetchone()
        if not role or any(role.values()):
            raise ValueError('governance.privileged_runtime_role')
        control = control_state(conn)
        if control is None:
            raise ValueError('governance.identity_schema_required')
        cursor.execute('SELECT position FROM agentos.installation_security_head WHERE singleton FOR UPDATE')
        verify(conn)
        control = control_state(conn)
        if control['schema_version'] == VERSION:
            settings = cursor.execute('SELECT origin,rp_id FROM agentos.auth_settings').fetchone()
            if settings != dict(origin=rp.origin,rp_id=rp.rp_id):
                raise ValueError('governance.relying_party_migration_required')
            return
        if control['schema_version'] != base.VERSION or control['mode'] != 'legacy' or control['recovery_required']:
            raise ValueError('governance.auth_upgrade_refused')
        before = capture(cursor, 'governance_control', singleton=True)
        cursor.execute(DDL)
        for table in EXTRA_TABLES:
            name = sql.Identifier('agentos', table)
            cursor.execute(sql.SQL('ALTER TABLE {} ENABLE ROW LEVEL SECURITY').format(name))
            cursor.execute(sql.SQL('ALTER TABLE {} FORCE ROW LEVEL SECURITY').format(name))
            cursor.execute(sql.SQL('REVOKE ALL ON {} FROM PUBLIC, {}').format(name,sql.Identifier(runtime_role)))
            cursor.execute(sql.SQL('CREATE POLICY administration ON {} TO {} USING(true) WITH CHECK(true)')
                           .format(name,sql.Identifier(row['owner'])))
        settings = capture(cursor, 'auth_settings', singleton=True)
        cursor.execute('INSERT INTO agentos.auth_settings(singleton,origin,rp_id) VALUES(true,%s,%s)', (rp.origin,rp.rp_id))
        cursor.execute('UPDATE agentos.governance_control SET schema_version=%s,schema_digest=%s,catalog_digest=%s WHERE singleton',
                       (VERSION,DIGEST,signature(conn,TABLES)))
        append(cursor, control, operation='schema.auth_upgrade', target=control['installation_id'], captures=[before,settings])
        verify(conn)
