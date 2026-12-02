"""An authentication request role has no schema-owner or workspace authority."""

READ = ('governance_control','auth_settings','auth_owner_setup','auth_enrollment_grants',
        'auth_accounts','auth_profiles','auth_passkeys','auth_recovery_codes','auth_sessions',
        'auth_session_evidence','auth_challenges','auth_rate_buckets',
        'installation_security_head','installation_security_journal')
WRITE = ('auth_passkeys','auth_recovery_codes','auth_sessions','auth_session_evidence','auth_challenges','auth_rate_buckets')
UPDATES = (('governance_control','authority_epoch'),('auth_settings','bootstrap_closed'),
           ('auth_accounts','status,authority_epoch,version'),('auth_enrollment_grants','consumed_at,challenge_id,finished_at'),
           ('installation_security_head','position,hash'))


def grant(cursor, role):
    from psycopg import sql
    who = sql.Identifier(role)
    cursor.execute(sql.SQL('GRANT USAGE ON SCHEMA agentos TO {}').format(who))
    for table in READ:
        name = sql.Identifier('agentos',table)
        cursor.execute(sql.SQL('GRANT SELECT ON {} TO {}').format(name,who))
        cursor.execute(sql.SQL('CREATE POLICY authentication_service ON {} TO {} USING(true) WITH CHECK(true)').format(name,who))
    for table in WRITE:
        cursor.execute(sql.SQL('GRANT INSERT,UPDATE ON {} TO {}').format(sql.Identifier('agentos',table),who))
    for table,columns in UPDATES:
        cursor.execute(sql.SQL('GRANT UPDATE ({}) ON {} TO {}').format(
            sql.SQL(',').join(sql.Identifier(c) for c in columns.split(',')),sql.Identifier('agentos',table),who))
    cursor.execute(sql.SQL('GRANT INSERT ON agentos.installation_security_journal TO {}').format(who))


def configured_request(cursor):
    if cursor.execute("SELECT to_regclass('agentos.auth_owner_setup') AS present").fetchone()['present'] is None:
        return False
    row = cursor.execute('SELECT request_role=current_user AS matched FROM agentos.auth_owner_setup WHERE singleton').fetchone()
    return bool(row and row['matched'])


def permitted(cursor):
    if not configured_request(cursor):
        return False
    row = cursor.execute("SELECT s.request_role,s.ready,r.rolname,r.rolsuper,r.rolbypassrls,r.rolcreaterole,"
                         "r.rolcreatedb,r.rolreplication,r.rolinherit,r.rolcanlogin,"
                         "EXISTS(SELECT 1 FROM pg_auth_members m WHERE m.member=r.oid) AS memberships,"
                         "pg_has_role(current_user,n.nspowner,'MEMBER') AS owner FROM agentos.auth_owner_setup s "
                         "JOIN pg_roles r ON r.rolname=current_user JOIN pg_namespace n ON n.nspname='agentos' WHERE singleton").fetchone()
    if not (row and row['ready'] and row['rolcanlogin'] and row['request_role']==row['rolname']
            and not any(row[k] for k in ('rolsuper','rolbypassrls','rolcreaterole','owner','rolcreatedb','rolreplication','rolinherit','memberships'))):
        return False
    from .governance_layout import signature
    from .governance_owner_schema import TABLES
    with cursor.connection.transaction():
        expected=cursor.execute('SELECT catalog_digest FROM agentos.governance_control WHERE singleton').fetchone()['catalog_digest']
        return signature(cursor.connection,TABLES)==expected
