"""Purpose, browser, account, session and restore-bound one-use ceremonies."""

from datetime import timedelta
import hashlib
import hmac
import re
import secrets
from uuid import UUID, uuid4

from agentos import governance_webauthn as webauthn
from .governance_auth_store import AuthStore, digest, secret
from .governance_rows import capture


def create(cursor, control, now, *, purpose, account=None, session=None, enrollment_grant=None, owner_recovery=False):
    from psycopg.types.json import Jsonb
    ident, challenge, browser = uuid4(), secrets.token_bytes(32), secret()
    rp = AuthStore.rp(cursor)
    binding = dict(origin=rp.origin,rp_id=rp.rp_id,generation=str(control['recovery_generation']),
                   installation_epoch=control['authority_epoch'],
                   account_epoch=account['authority_epoch'] if account else None,browser_hash=digest(browser).hex())
    if enrollment_grant is not None:
        binding['enrollment_grant'] = str(enrollment_grant)
    if owner_recovery:
        binding['owner_recovery'] = True
    prior = capture(cursor,'auth_challenges',id=ident)
    cursor.execute('INSERT INTO agentos.auth_challenges '
        '(id,account_id,session_id,purpose,challenge_hash,binding,created_at,expires_at) VALUES(%s,%s,%s,%s,%s,%s,%s,%s)',
        (ident,account['id'] if account else None,session,purpose,hashlib.sha256(challenge).digest(),Jsonb(binding),now,now+timedelta(minutes=5)))
    return dict(id=ident,challenge=challenge,browser_token=browser,rp=rp), prior


def current(cursor, control, now, ticket, *, purposes, session_token=None):
    try:
        browser, challenge = ticket['browser_token'], ticket['challenge']
        if (not isinstance(ticket['id'],UUID) or type(browser) is not str or not re.fullmatch('[A-Za-z0-9_-]{43}',browser)
                or type(challenge) is not bytes or len(challenge)!=32):
            raise webauthn.AuthenticationError()
        row = cursor.execute('SELECT * FROM agentos.auth_challenges WHERE id=%s FOR UPDATE', (ticket['id'],)).fetchone()
        if (not row or row['purpose'] not in purposes or row['consumed_at'] is not None or row['revoked_at'] is not None
                or now < row['created_at'] or now >= row['expires_at']
                or not hmac.compare_digest(bytes(row['challenge_hash']),hashlib.sha256(challenge).digest())):
            raise webauthn.AuthenticationError()
        binding, rp = row['binding'], AuthStore.rp(cursor)
        if (binding['generation'] != str(control['recovery_generation']) or binding['origin'] != rp.origin
                or binding['rp_id'] != rp.rp_id or binding['installation_epoch'] != control['authority_epoch']
                or not hmac.compare_digest(binding['browser_hash'],digest(browser).hex())):
            raise webauthn.AuthenticationError()
        owner_recovery = row['purpose']=='recover' and binding.get('owner_recovery') is True
        if owner_recovery != bool(control['recovery_required']):
            raise webauthn.AuthenticationError()
        if row['purpose'] in ('enroll','recover') and not owner_recovery and row['session_id'] is None:
            raise webauthn.AuthenticationError()
        account = AuthStore.account(cursor,row['account_id'],enrollment=row['purpose']=='bootstrap' or owner_recovery) if row['account_id'] else None
        if account is not None and account['authority_epoch'] != binding['account_epoch']:
            raise webauthn.AuthenticationError()
        if row['session_id'] is not None:
            session, session_account = AuthStore.session(cursor,control,now,session_token,recovery=row['purpose']=='recover')
            if session['id'] != row['session_id'] or session_account['id'] != row['account_id']:
                raise webauthn.AuthenticationError()
            if row['purpose']=='enroll' and not timedelta(0) <= now-session['authenticated_at'] < timedelta(minutes=15):
                raise webauthn.AuthenticationError()
        elif session_token is not None:
            raise webauthn.AuthenticationError()
        if row['purpose']=='bootstrap':
            if cursor.execute('SELECT bootstrap_closed FROM agentos.auth_settings').fetchone()['bootstrap_closed']:
                raise webauthn.AuthenticationError()
        if control['schema_version']>=4 and (row['purpose']=='bootstrap' or owner_recovery):
            grant = cursor.execute('SELECT * FROM agentos.auth_enrollment_grants WHERE id=%s FOR UPDATE',
                                   (UUID(binding['enrollment_grant']),)).fetchone()
            if (not grant or grant['account_id']!=row['account_id'] or grant['challenge_id']!=row['id']
                    or grant['consumed_at'] is None or grant['revoked_at'] is not None or grant['finished_at'] is not None
                    or grant['generation']!=control['recovery_generation']
                    or grant['kind']!=('recovery' if owner_recovery else 'bootstrap')):
                raise webauthn.AuthenticationError()
        return row, account, rp
    except (KeyError,TypeError,ValueError):
        raise webauthn.AuthenticationError() from None


def consume(cursor, row, now):
    prior = capture(cursor,'auth_challenges',id=row['id'])
    cursor.execute('UPDATE agentos.auth_challenges SET consumed_at=%s WHERE id=%s', (now,row['id']))
    return prior


def reject(store, ticket, request, *, purposes, purpose, session_token=None, reason='authentication_failed'):
    with store.transaction() as (cursor,control,now):
        captures = []
        try:
            row, _, _ = current(cursor,control,now,ticket,purposes=purposes,session_token=session_token)
            captures.append(consume(cursor,row,now))
        except webauthn.AuthenticationError:
            pass
        store.record(cursor,control,request,purpose,'auth.denied',captures,outcome='denied',reason=reason)
    raise webauthn.AuthenticationError(reason)
