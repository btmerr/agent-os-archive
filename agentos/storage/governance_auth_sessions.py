"""Session use, revocation and recovery-code commitments for auth ceremonies."""

from datetime import timedelta
import hashlib
import secrets
from uuid import uuid4

from agentos.governance_webauthn import AuthenticationError
from .governance_auth_store import AuthStore, secret
from .governance_rows import capture


def recovery_verifier(raw, salt):
    return hashlib.scrypt(raw.encode('ascii'),salt=bytes(salt),n=32768,r=8,p=1,dklen=64,maxmem=67108864)


def prepare_codes():
    # Called after a valid registration only. Codes leave the process once,
    # after commit; immutable history receives commitments to verifiers.
    prepared = []
    for _ in range(10):
        ident, raw, salt = uuid4(), secret(), secrets.token_bytes(32)
        prepared.append((ident,raw,salt,recovery_verifier(raw,salt)))
    return prepared


def store_codes(cursor, account, prepared):
    codes, changes = [], []
    for ident,raw,salt,verifier in prepared:
        changes.append(capture(cursor,'auth_recovery_codes',id=ident))
        cursor.execute('INSERT INTO agentos.auth_recovery_codes(id,account_id,salt,verifier) VALUES(%s,%s,%s,%s)',
                       (ident,account,salt,verifier))
        codes.append(str(ident)+'.'+raw)
    return codes, changes


def revoke_account(cursor, account, now, *, credentials=False):
    changes = [capture(cursor,'auth_accounts',id=account),capture(cursor,'governance_control',singleton=True)]
    cursor.execute('UPDATE agentos.auth_accounts SET authority_epoch=authority_epoch+1,version=version+1 WHERE id=%s', (account,))
    cursor.execute('UPDATE agentos.governance_control SET authority_epoch=authority_epoch+1 WHERE singleton')
    tables = [('auth_sessions','id'),('auth_challenges','id')]
    if credentials:
        tables.extend([('auth_passkeys','credential_id'),('auth_recovery_codes','id')])
    from psycopg import sql
    for table, key in tables:
        rows = cursor.execute(sql.SQL('SELECT {} FROM {} WHERE account_id=%s AND revoked_at IS NULL FOR UPDATE')
                              .format(sql.Identifier(key),sql.Identifier('agentos',table)), (account,)).fetchall()
        changes.extend(capture(cursor,table,**{key:row[key]}) for row in rows)
        cursor.execute(sql.SQL('UPDATE {} SET revoked_at=%s WHERE account_id=%s AND revoked_at IS NULL')
                       .format(sql.Identifier('agentos',table)), (now,account))
    return changes


class Sessions(AuthStore):
    def resolve(self, value):
        request, result = uuid4(), None
        with self.transaction() as (cursor,control,now):
            try:
                row, account = self.session(cursor,control,now,value)
            except AuthenticationError:
                self.record(cursor,control,request,'session','auth.denied',outcome='denied',reason='authentication_failed')
            else:
                prior = capture(cursor,'auth_sessions',id=row['id'])
                cursor.execute('UPDATE agentos.auth_sessions SET last_seen_at=%s WHERE id=%s', (now,row['id']))
                self.record(cursor,control,request,'session','auth.session',[prior],actor=account['id'],subject=account['id'],session=row['id'])
                result = dict(account_id=account['id'],session_id=row['id'],authenticated_at=row['authenticated_at'],
                              expires_at=row['expires_at'],authority_epoch=account['authority_epoch'],
                              recovery_generation=control['recovery_generation'])
        if result is None:
            raise AuthenticationError()
        return result

    def logout(self, value):
        request = uuid4()
        with self.transaction() as (cursor,control,now):
            try:
                row, account = self.session(cursor,control,now,value)
            except AuthenticationError:
                self.record(cursor,control,request,'logout','auth.denied',outcome='denied',reason='authentication_failed')
                return
            changes = [capture(cursor,'auth_sessions',id=row['id'])]
            cursor.execute('UPDATE agentos.auth_sessions SET revoked_at=%s WHERE id=%s', (now,row['id']))
            for challenge in cursor.execute('SELECT id FROM agentos.auth_challenges WHERE session_id=%s AND revoked_at IS NULL', (row['id'],)).fetchall():
                changes.append(capture(cursor,'auth_challenges',id=challenge['id']))
            cursor.execute('UPDATE agentos.auth_challenges SET revoked_at=%s WHERE session_id=%s AND revoked_at IS NULL', (now,row['id']))
            self.record(cursor,control,request,'logout','auth.logout',changes,actor=account['id'],subject=account['id'],session=row['id'])

    def revoke_passkey(self, value, credential_id):
        request, denied = uuid4(), False
        with self.transaction() as (cursor,control,now):
            try:
                row, account = self.session(cursor,control,now,value)
                if now >= row['authenticated_at'] + timedelta(minutes=15):
                    raise AuthenticationError()
                key = cursor.execute('SELECT * FROM agentos.auth_passkeys WHERE credential_id=%s FOR UPDATE', (credential_id,)).fetchone()
                active = cursor.execute('SELECT count(*) AS n FROM agentos.auth_passkeys WHERE account_id=%s AND revoked_at IS NULL', (account['id'],)).fetchone()['n']
                if not key or key['account_id'] != account['id'] or key['revoked_at'] is not None or active < 2:
                    raise AuthenticationError()
            except AuthenticationError:
                denied = True
                self.record(cursor,control,request,'revoke','auth.denied',outcome='denied',reason='authentication_failed')
            else:
                changes = [capture(cursor,'auth_passkeys',credential_id=credential_id)]
                changes.extend(revoke_account(cursor,account['id'],now))
                cursor.execute('UPDATE agentos.auth_passkeys SET revoked_at=%s WHERE credential_id=%s', (now,credential_id))
                self.record(cursor,control,request,'revoke','auth.credential_revoke',changes,actor=account['id'],subject=account['id'],session=row['id'])
        if denied:
            raise AuthenticationError()
