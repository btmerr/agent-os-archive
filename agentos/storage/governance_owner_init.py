"""Host-only, resumable first-owner setup. Does not enable product admission."""

from datetime import timedelta
import hmac
from uuid import UUID,uuid4

from agentos import governance_host_files as files, governance_owner_materials as materials
from agentos.governance_webauthn import RelyingParty
from . import governance_schema, governance_auth_schema, governance_owner_schema, governance_journal as journal
from .governance_recovery import verify
from .governance_identity import BootstrapIdentities
from .governance_rows import capture
from .governance_auth_store import secret,digest,token


def owner_context(cursor, workspace, principal, project):
    if not all(isinstance(value,UUID) for value in (workspace,principal,project)):
        raise ValueError('governance.invalid_identity')
    row = cursor.execute("SELECT p.person_id FROM agentos.principals p JOIN agentos.memberships m "
        "ON m.workspace_id=p.workspace_id AND m.principal_id=p.id WHERE p.workspace_id=%s AND p.id=%s "
        "AND m.project_id=%s AND m.role='owner' AND NOT p.revoked AND p.person_id IS NOT NULL",
        (workspace,principal,project)).fetchone()
    if not row:
        raise ValueError('governance.explicit_owner_required')


def initialize(conn, root, *, workspace, principal, project, origin, rp_id, runtime_role, kit_path, backup_path):
    from psycopg.rows import dict_row
    from psycopg.conninfo import make_conninfo
    from psycopg.pq import TransactionStatus
    if not conn.autocommit or conn.info.transaction_status!=TransactionStatus.IDLE:
        raise ValueError('governance.auth_outer_transaction_forbidden')
    rp = RelyingParty(origin,rp_id)
    with conn.cursor(row_factory=dict_row) as cursor:
        allowed = cursor.execute("SELECT pg_has_role(current_user,nspowner,'MEMBER') AS allowed FROM pg_namespace WHERE nspname='agentos'").fetchone()
        if not allowed or not allowed['allowed']:
            raise ValueError('governance.administration_required')
    with files.locked(root) as root,conn.cursor(row_factory=dict_row) as cursor:
        owner_context(cursor,workspace,principal,project)
        present = cursor.execute("SELECT to_regclass('agentos.governance_control') AS present").fetchone()['present']
        if not present:
            governance_schema.install(conn,runtime_role=runtime_role)
        version = cursor.execute('SELECT schema_version FROM agentos.governance_control').fetchone()['schema_version']
        if version<governance_owner_schema.VERSION:
            governance_auth_schema.install(conn,runtime_role=runtime_role,origin=rp.origin,rp_id=rp.rp_id)
        observed = verify(conn)
        if observed['recovery_required']:
            raise ValueError('governance.offline_recovery_required')
        setup = cursor.execute('SELECT * FROM agentos.auth_owner_setup').fetchone() if version==4 else None
        if version==4 and setup is None:
            raise ValueError('governance.owner_setup_incomplete')
        if setup:
            profile,key = materials.existing(root,setup)
            expected = profile['binding']
            if any(expected[name]!=str(value) for name,value in dict(workspace=workspace,principal=principal,project=project,origin=origin,rp_id=rp_id).items()):
                raise ValueError('governance.host_setup_mismatch')
        else:
            if (cursor.execute("SELECT 1 FROM agentos.auth_accounts WHERE status='active' LIMIT 1").fetchone()
                    or cursor.execute('SELECT bootstrap_closed FROM agentos.auth_settings').fetchone()['bootstrap_closed']):
                raise ValueError('governance.owner_already_enrolled')
            profile,key,commitments = materials.prepare(root,installation=UUID(observed['head']['installation_id']),
                workspace=workspace,principal=principal,project=project,origin=origin,rp_id=rp_id,
                kit_path=kit_path,backup_path=backup_path,head=observed['head'])
            with conn.transaction():
                governance_owner_schema.install(conn,request_role=profile['request_role'],password=profile['password'])
                _prepare_database(conn,profile,key,commitments,workspace,principal,project)
        request_config = dict(schema='agentos.auth-connection.v1',installation=profile['binding']['installation'],
            role=profile['request_role'],origin=rp.origin,rp_id=rp.rp_id,csrf_secret=profile['csrf_secret'],
            dsn=make_conninfo(conn.info.dsn,user=profile['request_role'],password=profile['password']))
        files.write_once(root/'request-connection.json',request_config)
        link = _ready_link(conn,root,profile)
        return dict(status='enrollment_ready' if link else 'already_enrolled',account_id=profile['account_id'],
            enrollment_url=rp.origin+'/auth/enroll#'+link if link else None,key_id=key['key_id'],
            recovery_kit=profile['binding']['kit_path'],signing_key_backup=profile['binding']['backup_path'],
            request_connection=str(root/'request-connection.json'),product_access_enabled=False)


def _prepare_database(conn, profile, key, commitments, workspace, principal, project):
    from psycopg.rows import dict_row
    account = UUID(profile['account_id'])
    with conn.transaction(),conn.cursor(row_factory=dict_row) as cursor:
        cursor.execute('SELECT position FROM agentos.installation_security_head WHERE singleton FOR UPDATE')
        owner_context(cursor,workspace,principal,project)
        control = cursor.execute('SELECT * FROM agentos.governance_control').fetchone()
        if control['mode']!='legacy' or control['recovery_required'] or cursor.execute('SELECT 1 FROM agentos.auth_owner_setup').fetchone():
            raise ValueError('governance.owner_prepare_refused')
        identities = BootstrapIdentities(conn)
        identities.create_account('Installation owner',identity=account)
        identities.link_human(account,workspace,principal)
        prior = capture(cursor,'auth_owner_setup',singleton=True)
        cursor.execute('INSERT INTO agentos.auth_owner_setup(singleton,account_id,generation,signing_public_key,key_id,material_digest,kit_digest,backup_digest,request_role) '
            'VALUES(true,%s,%s,%s,%s,%s,%s,%s,%s)',(account,UUID(profile['generation']),bytes.fromhex(key['public_key']),key['key_id'],
                commitments['material'],commitments['kit'],commitments['backup'],profile['request_role']))
        journal.append(cursor,control,operation='owner.prepare',target=account,captures=[prior])


def _ready_link(conn, root, profile):
    from psycopg.rows import dict_row
    with conn.transaction(),conn.cursor(row_factory=dict_row) as cursor:
        cursor.execute('SELECT position FROM agentos.installation_security_head WHERE singleton FOR UPDATE')
        control = cursor.execute('SELECT * FROM agentos.governance_control').fetchone()
        if control['recovery_required'] or control['mode']!='legacy':
            raise ValueError('governance.owner_prepare_refused')
        setup = cursor.execute('SELECT * FROM agentos.auth_owner_setup FOR UPDATE').fetchone()
        materials.existing(root,setup)
        if cursor.execute('SELECT bootstrap_closed FROM agentos.auth_settings').fetchone()['bootstrap_closed']:
            return None
        now = cursor.execute('SELECT clock_timestamp() AS now').fetchone()['now']
        prior_grants = cursor.execute('SELECT * FROM agentos.auth_enrollment_grants ORDER BY created_at DESC FOR UPDATE').fetchall()
        for grant in prior_grants:
            if grant['revoked_at'] is None and grant['consumed_at'] is None and now<grant['expires_at']:
                link = files.read(root/('link-'+str(grant['id'])+'.json'))
                if link.get('id')!=str(grant['id']):
                    raise ValueError('governance.host_link_mismatch')
                _,raw = token(link['id']+'.'+link['secret'])
                if not hmac.compare_digest(digest(raw),bytes(grant['token_hash'])):
                    raise ValueError('governance.host_link_mismatch')
                return str(grant['id'])+'.'+link['secret']
        ident,raw = uuid4(),secret()
        files.write_once(root/('link-'+str(ident)+'.json'),dict(id=str(ident),secret=raw))
        changes = [capture(cursor,'auth_owner_setup',singleton=True),capture(cursor,'auth_enrollment_grants',id=ident)]
        changes.extend(capture(cursor,'auth_enrollment_grants',id=g['id']) for g in prior_grants if g['revoked_at'] is None)
        cursor.execute('UPDATE agentos.auth_enrollment_grants SET revoked_at=%s WHERE revoked_at IS NULL',(now,))
        cursor.execute('INSERT INTO agentos.auth_enrollment_grants(id,account_id,generation,token_hash,created_at,expires_at) VALUES(%s,%s,%s,%s,%s,%s)',
            (ident,UUID(profile['account_id']),control['recovery_generation'],digest(raw),now,now+timedelta(minutes=10)))
        cursor.execute('UPDATE agentos.auth_owner_setup SET ready=true WHERE singleton')
        journal.append(cursor,control,operation='owner.ready' if not setup['ready'] else 'owner.link_renew',
                       target=setup['account_id'],captures=changes)
    return str(ident)+'.'+raw
