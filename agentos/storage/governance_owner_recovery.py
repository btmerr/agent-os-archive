"""Offline owner recovery revokes credentials; work reconciliation stays separate."""

from datetime import timedelta
import hmac
from uuid import UUID,uuid4

from agentos import governance_host_files as files, governance_owner_materials as materials, governance_owner_rotation as rotation
from agentos.governance_signing import verify_checkpoint,identity
from .governance_auth_store import secret,digest
from .governance_auth_sessions import recovery_verifier
from .governance_rows import capture
from . import governance_journal as journal, governance_recovery as recovery


def recover(conn, root, *, kit_path, new_kit_path=None, backup_path=None, restore_signing_key=None, resume=False):
    from psycopg.rows import dict_row
    from psycopg.pq import TransactionStatus
    if not conn.autocommit or conn.info.transaction_status!=TransactionStatus.IDLE:
        raise ValueError('governance.auth_outer_transaction_forbidden')
    with conn.cursor(row_factory=dict_row) as cursor:
        allowed = cursor.execute("SELECT pg_has_role(current_user,nspowner,'MEMBER') AS allowed FROM pg_namespace WHERE nspname='agentos'").fetchone()
        if not allowed or not allowed['allowed']:
            raise ValueError('governance.administration_required')
    with files.locked(root) as root,conn.cursor(row_factory=dict_row) as cursor:
        snapshot = recovery.verify(conn)
        setup = cursor.execute('SELECT * FROM agentos.auth_owner_setup').fetchone()
        kit = files.read(kit_path)
        if (files.fingerprint(kit)!=setup['kit_digest'] or kit['generation']!=str(setup['generation'])
                or kit['installation']!=snapshot['head']['installation_id']):
            raise ValueError('governance.offline_proof_invalid')
        if restore_signing_key is not None:
            saved = files.read(restore_signing_key)
            key = {name:saved[name] for name in ('installation','key_id','public_key','private_key')}
            identity(key)
            if key['key_id']!=setup['key_id'] or key['installation']!=kit['installation']:
                raise ValueError('governance.signing_identity_mismatch')
            files.write_once(root/'signing-key.json',key)
        profile,key = materials.existing(root,setup)
        head = verify_checkpoint(kit['audit']['checkpoint'],trusted_public_key=key['public_key'])
        saved = cursor.execute('SELECT hash FROM agentos.installation_security_journal WHERE position=%s',(head['position'],)).fetchone()
        if head['installation_id']!=kit['installation'] or not saved or saved['hash']!=head['hash']:
            raise ValueError('governance.trusted_checkpoint_missing')
        initial = files.read(root/'setup.json')['generation']==profile['generation']
        verifier = files.read(root/('recovery-verifier.json' if initial else 'recovery-'+profile['generation']+'.json'))
        if not hmac.compare_digest(recovery_verifier(kit['recovery']['secret'],bytes.fromhex(verifier['salt'])),bytes.fromhex(verifier['verifier'])):
            raise ValueError('governance.offline_proof_invalid')
        if resume:
            from .governance_owner_resume import resume as resume_current
            return resume_current(conn,root,setup,profile,key)
        if new_kit_path is None or backup_path is None:
            raise ValueError('governance.replacement_outputs_required')
        replacement,commitments = rotation.prepare(root,profile,key,kit_path=new_kit_path,backup_path=backup_path,head=snapshot['head'])
        grant_id,raw = uuid4(),secret()
        files.write_once(root/('link-'+str(grant_id)+'.json'),dict(id=str(grant_id),secret=raw))
        result = _commit(conn,setup,replacement,commitments,grant_id,raw)
        return dict(status='owner_recovery_ready',enrollment_url=profile['binding']['origin']+'/auth/owner-recovery#'+str(grant_id)+'.'+raw,
                    recovery_kit=replacement['binding']['kit_path'],key_id=key['key_id'],recovery_required=True,
                    product_access_enabled=False,external_effects_reconciled=False,fencing=result)


def _commit(conn, before, profile, commitments, grant_id, raw):
    from psycopg.rows import dict_row
    from .bearer import CredentialAdmin
    from .bearer_history import verify as verify_bearers
    from .journal import verify as verify_journal
    with conn.transaction(),conn.cursor(row_factory=dict_row) as cursor:
        cursor.execute('SELECT position FROM agentos.installation_security_head WHERE singleton FOR UPDATE')
        current = cursor.execute('SELECT * FROM agentos.auth_owner_setup FOR UPDATE').fetchone()
        if current!=before:
            raise ValueError('governance.offline_proof_consumed')
        # A host recovery command does not establish that OS workers stopped.
        # Revoke authority only; never rewrite process/job/effect recovery state.
        fenced = recovery.fence(conn)
        legacy=0
        workspaces=cursor.execute('SELECT id FROM agentos.workspaces ORDER BY id').fetchall()
        for workspace in workspaces:
            cursor.execute('SELECT position FROM agentos.journal_heads WHERE workspace_id=%s FOR UPDATE',(workspace['id'],))
            if not verify_journal(conn,workspace['id'])['healthy']:
                raise ValueError('governance.legacy_history_invalid')
            verify_bearers(conn,workspace['id'])
            legacy+=CredentialAdmin(conn,workspace['id']).fence()['fenced_credentials']
        fenced.update(legacy_credentials_fenced=legacy,core_fencing_complete=False,worker_quiescence_verified=False)
        control = cursor.execute('SELECT * FROM agentos.governance_control').fetchone()
        now = cursor.execute('SELECT clock_timestamp() AS now').fetchone()['now']
        changes = [capture(cursor,'auth_owner_setup',singleton=True),capture(cursor,'auth_accounts',id=current['account_id']),
                   capture(cursor,'auth_enrollment_grants',id=grant_id)]
        cursor.execute("UPDATE agentos.auth_accounts SET status='enrollment',version=version+1 WHERE id=%s",(current['account_id'],))
        cursor.execute('UPDATE agentos.auth_owner_setup SET generation=%s,material_digest=%s,kit_digest=%s,backup_digest=%s WHERE singleton',
                       (UUID(profile['generation']),commitments['material'],commitments['kit'],commitments['backup']))
        cursor.execute("INSERT INTO agentos.auth_enrollment_grants(id,account_id,kind,generation,token_hash,created_at,expires_at) VALUES(%s,%s,'recovery',%s,%s,%s,%s)",
                       (grant_id,current['account_id'],control['recovery_generation'],digest(raw),now,now+timedelta(minutes=10)))
        journal.append(cursor,control,operation='owner.recover',target=current['account_id'],captures=changes)
        recovery.verify(conn)
    return fenced
