"""Resume a committed owner-recovery generation using its current offline kit."""

from datetime import timedelta
import hmac
from uuid import uuid4
from agentos import governance_host_files as files
from .governance_auth_store import token,digest,secret
from .governance_rows import capture
from . import governance_journal as journal


def resume(conn, root, expected, profile, key):
    from psycopg.rows import dict_row
    with conn.transaction(),conn.cursor(row_factory=dict_row) as cursor:
        cursor.execute('SELECT position FROM agentos.installation_security_head WHERE singleton FOR UPDATE')
        setup=cursor.execute('SELECT * FROM agentos.auth_owner_setup FOR UPDATE').fetchone()
        control=cursor.execute('SELECT * FROM agentos.governance_control').fetchone()
        if setup!=expected or not control['recovery_required']:
            raise ValueError('governance.recovery_not_pending')
        grants=cursor.execute("SELECT * FROM agentos.auth_enrollment_grants WHERE kind='recovery' AND generation=%s ORDER BY created_at DESC FOR UPDATE",
                              (control['recovery_generation'],)).fetchall()
        now=cursor.execute('SELECT clock_timestamp() AS now').fetchone()['now']
        result=dict(status='owner_recovery_ready',key_id=key['key_id'],recovery_required=True,
                    product_access_enabled=False,external_effects_reconciled=False,core_fencing_complete=False)
        if any(g['finished_at'] is not None for g in grants):
            return dict(result,status='owner_recovery_enrolled',enrollment_url=None)
        for grant in grants:
            if grant['revoked_at'] is None and grant['consumed_at'] is None and now<grant['expires_at']:
                cached=files.read(root/('link-'+str(grant['id'])+'.json'))
                ident,raw=token(cached['id']+'.'+cached['secret'])
                if ident!=grant['id'] or not hmac.compare_digest(digest(raw),bytes(grant['token_hash'])):
                    raise ValueError('governance.host_link_mismatch')
                return dict(result,enrollment_url=profile['binding']['origin']+'/auth/owner-recovery#'+str(ident)+'.'+raw)
        ident,raw=uuid4(),secret()
        files.write_once(root/('link-'+str(ident)+'.json'),dict(id=str(ident),secret=raw))
        changes=[capture(cursor,'auth_enrollment_grants',id=ident)]
        for grant in grants:
            if grant['revoked_at'] is None:
                changes.append(capture(cursor,'auth_enrollment_grants',id=grant['id']))
                cursor.execute('UPDATE agentos.auth_enrollment_grants SET revoked_at=%s WHERE id=%s',(now,grant['id']))
        cursor.execute("INSERT INTO agentos.auth_enrollment_grants(id,account_id,kind,generation,token_hash,created_at,expires_at) VALUES(%s,%s,'recovery',%s,%s,%s,%s)",
                       (ident,setup['account_id'],control['recovery_generation'],digest(raw),now,now+timedelta(minutes=10)))
        journal.append(cursor,control,operation='owner.link_renew',target=setup['account_id'],captures=changes)
    return dict(result,enrollment_url=profile['binding']['origin']+'/auth/owner-recovery#'+str(ident)+'.'+raw)
