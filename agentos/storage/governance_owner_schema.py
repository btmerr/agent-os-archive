"""Host enrollment grants and a non-owner database role for auth-only requests."""

import hashlib
from . import governance_auth_schema as base
from .governance_owner_role import READ, WRITE, UPDATES

VERSION = 4
EXTRA_TABLES = ('auth_owner_setup','auth_enrollment_grants')
TABLES = (*base.TABLES,*EXTRA_TABLES)
DDL = """
CREATE TABLE agentos.auth_owner_setup(
 singleton boolean PRIMARY KEY DEFAULT true CHECK(singleton),
 account_id uuid NOT NULL REFERENCES agentos.auth_accounts(id),
 generation uuid NOT NULL, signing_public_key bytea NOT NULL CHECK(octet_length(signing_public_key)=32),
 key_id text NOT NULL, material_digest text NOT NULL, kit_digest text NOT NULL,
 backup_digest text NOT NULL, request_role text NOT NULL, ready boolean NOT NULL DEFAULT false);
CREATE TABLE agentos.auth_enrollment_grants(
 id uuid PRIMARY KEY, account_id uuid NOT NULL REFERENCES agentos.auth_accounts(id),
 kind text NOT NULL DEFAULT 'bootstrap' CHECK(kind IN ('bootstrap','recovery')),
 generation uuid NOT NULL, token_hash bytea NOT NULL UNIQUE CHECK(octet_length(token_hash)=32),
 created_at timestamptz NOT NULL, expires_at timestamptz NOT NULL,
 consumed_at timestamptz, finished_at timestamptz, revoked_at timestamptz,
 challenge_id uuid UNIQUE REFERENCES agentos.auth_challenges(id),
 CHECK(expires_at>created_at AND expires_at<=created_at+interval '10 minutes'),
 CHECK((consumed_at IS NULL)=(challenge_id IS NULL)),
 CHECK(consumed_at IS NULL OR (consumed_at>=created_at AND consumed_at<expires_at)),
 CHECK(finished_at IS NULL OR consumed_at IS NOT NULL));
"""
DIGEST = hashlib.sha256((base.DIGEST+DDL+repr((READ,WRITE,UPDATES))+'owner-enrollment.v4').encode()).hexdigest()


def install(conn, *, request_role, password):
    from psycopg import sql
    from psycopg.rows import dict_row
    from .governance_recovery import control_state, verify
    from .governance_layout import signature
    from .governance_rows import capture
    from .governance_journal import append
    with conn.transaction(),conn.cursor(row_factory=dict_row) as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(hashtext('agentos.governance.schema'))")
        owner = cursor.execute("SELECT pg_get_userbyid(nspowner) AS name,pg_has_role(current_user,nspowner,'MEMBER') AS allowed FROM pg_namespace WHERE nspname='agentos'").fetchone()
        if not owner or not owner['allowed']:
            raise ValueError('governance.administration_required')
        cursor.execute('SELECT position FROM agentos.installation_security_head WHERE singleton FOR UPDATE')
        verify(conn)
        control = control_state(conn)
        if control['schema_version']==VERSION:
            return
        if control['schema_version']!=base.VERSION or control['mode']!='legacy' or control['recovery_required']:
            raise ValueError('governance.owner_upgrade_refused')
        expected = 'aos_auth_'+control['installation_id'].hex
        if request_role!=expected:
            raise ValueError('governance.request_role_mismatch')
        prior = capture(cursor,'governance_control',singleton=True)
        cursor.execute(sql.SQL('CREATE ROLE {} LOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS PASSWORD {}')
                       .format(sql.Identifier(request_role),sql.Literal(password)))
        cursor.execute(DDL)
        for table in EXTRA_TABLES:
            name = sql.Identifier('agentos',table)
            cursor.execute(sql.SQL('ALTER TABLE {} ENABLE ROW LEVEL SECURITY').format(name))
            cursor.execute(sql.SQL('ALTER TABLE {} FORCE ROW LEVEL SECURITY').format(name))
            cursor.execute(sql.SQL('REVOKE ALL ON {} FROM PUBLIC').format(name))
            cursor.execute(sql.SQL('CREATE POLICY administration ON {} TO {} USING(true) WITH CHECK(true)').format(name,sql.Identifier(owner['name'])))
        from .governance_owner_role import grant
        grant(cursor,request_role)
        cursor.execute('UPDATE agentos.governance_control SET schema_version=%s,schema_digest=%s,catalog_digest=%s WHERE singleton',
                       (VERSION,DIGEST,signature(conn,TABLES)))
        append(cursor,control,operation='schema.owner_upgrade',target=control['installation_id'],captures=[prior])
        verify(conn)
