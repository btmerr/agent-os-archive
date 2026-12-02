"""Serialized authentication mutations on an explicit administration connection.

This staged adapter supplies authentication facts, never workspace permission.
No ordinary startup or public route constructs it before admission is complete.
"""

from contextlib import contextmanager
from datetime import timedelta
import hashlib
import hmac
import re
import secrets
from uuid import UUID, uuid4

from agentos.governance_webauthn import AuthenticationError, RelyingParty
from . import governance_auth_schema as schema, governance_auth_audit as audit, governance_journal as journal
from .governance_rows import capture


def secret():
    return secrets.token_urlsafe(32)


def digest(value):
    return hashlib.sha256(value.encode('ascii')).digest()


def token(value):
    try:
        ident, raw = value.split('.')
        if not re.fullmatch(r'[A-Za-z0-9_-]{43}', raw) or str(UUID(ident)) != ident:
            raise ValueError()
        return UUID(ident), raw
    except (ValueError,AttributeError,TypeError):
        raise AuthenticationError() from None


class AuthStore:
    def __init__(self, conn):
        self.conn = conn

    def transaction(self):
        return self._transaction()

    @contextmanager
    def _transaction(self, *, recovering=False):
        from psycopg.rows import dict_row
        from psycopg.pq import TransactionStatus
        if self.conn.info.transaction_status != TransactionStatus.IDLE:
            raise ValueError('governance.auth_outer_transaction_forbidden')
        with self.conn.transaction(), self.conn.cursor(row_factory=dict_row) as cursor:
            cursor.execute('SET LOCAL search_path TO pg_catalog,agentos')
            owner = cursor.execute("SELECT pg_has_role(current_user,nspowner,'MEMBER') AS allowed "
                                   "FROM pg_namespace WHERE nspname='agentos'").fetchone()
            from .governance_owner_role import configured_request,permitted
            if not owner or not owner['allowed'] or configured_request(cursor):
                if not permitted(cursor):
                    raise ValueError('governance.administration_required')
            cursor.execute('SELECT position FROM agentos.installation_security_head WHERE singleton FOR UPDATE')
            control = cursor.execute('SELECT * FROM agentos.governance_control WHERE singleton').fetchone()
            from .governance_recovery import schema_definition
            selected = schema_definition(control['schema_version'])
            if (selected.VERSION < schema.VERSION or control['schema_digest'] != selected.DIGEST
                    or control['recovery_required'] != recovering):
                raise AuthenticationError()
            now = cursor.execute('SELECT clock_timestamp() AS now').fetchone()['now']
            yield cursor, control, now

    @staticmethod
    def rp(cursor):
        row = cursor.execute('SELECT origin,rp_id FROM agentos.auth_settings WHERE singleton').fetchone()
        return RelyingParty(**row)

    @staticmethod
    def record(cursor, control, request, purpose, operation, captures=(), **details):
        journal.append(cursor, control, operation=operation, target=details.get('subject') or control['installation_id'],
                       captures=captures, authentication=audit.detail(request,purpose,**details))

    def reserve_attempt(self, client_context, purpose, request):
        """Context is from the trusted transport, never forwarded request headers.

        Fixed hash buckets bound attacker-created rows. Collisions can tighten
        limits, never enlarge them. This reservation commits before cryptography.
        """
        if type(client_context) is not str or not 1 <= len(client_context) <= 200:
            raise ValueError('governance.client_context_required')
        bucket = int.from_bytes(hashlib.sha256((purpose+':'+client_context).encode()).digest()[:4], 'big') % 1024
        allowed, captures = True, []
        with self.transaction() as (cursor,control,now):
            for key, limit in ((-1,1000),(bucket,5 if purpose=='recover' else 10)):
                row = cursor.execute('SELECT * FROM agentos.auth_rate_buckets WHERE bucket=%s', (key,)).fetchone()
                fresh = row is None or now >= row['window_start'] + timedelta(minutes=1)
                if not fresh and row['attempts'] >= limit:
                    allowed = False
                    continue
                captures.append(capture(cursor,'auth_rate_buckets',bucket=key))
                cursor.execute('INSERT INTO agentos.auth_rate_buckets VALUES(%s,%s,1) '
                               'ON CONFLICT(bucket) DO UPDATE SET window_start=EXCLUDED.window_start,attempts=%s',
                               (key,now if fresh else row['window_start'],1 if fresh else row['attempts']+1))
            self.record(cursor,control,request,purpose,'auth.rate' if captures else 'auth.denied',captures,
                        outcome='started' if allowed else 'denied',reason=None if allowed else 'rate_limited')
        if not allowed:
            raise AuthenticationError('rate_limited')

    def denied(self, request, purpose, *, reason='authentication_failed'):
        with self.transaction() as (cursor,control,_):
            self.record(cursor,control,request,purpose,'auth.denied',outcome='denied',reason=reason)

    @staticmethod
    def account(cursor, ident, *, enrollment=False):
        row = cursor.execute('SELECT * FROM agentos.auth_accounts WHERE id=%s FOR UPDATE', (ident,)).fetchone()
        statuses = ('active','enrollment') if enrollment else ('active',)
        if row is None or row['status'] not in statuses:
            raise AuthenticationError()
        return row

    @staticmethod
    def session(cursor, control, now, value, *, recovery=False):
        ident, raw = token(value)
        row = cursor.execute('SELECT s.*,e.recovery_generation,e.authenticated_at,e.credential_id '
            'FROM agentos.auth_sessions s JOIN agentos.auth_session_evidence e ON e.session_id=s.id '
            'WHERE s.id=%s FOR UPDATE OF s,e', (ident,)).fetchone()
        if (not row or not hmac.compare_digest(bytes(row['secret_hash']),digest(raw)) or row['revoked_at'] is not None
                or row['recovery_generation'] != control['recovery_generation']
                or now < row['created_at'] or now >= row['expires_at']
                or now >= row['last_seen_at'] + timedelta(hours=1)
                or row['client'] != ('recovery' if recovery else 'web')):
            raise AuthenticationError()
        account = AuthStore.account(cursor,row['account_id'])
        if account['authority_epoch'] != row['authority_epoch']:
            raise AuthenticationError()
        if not recovery:
            key = cursor.execute('SELECT account_id,revoked_at FROM agentos.auth_passkeys WHERE credential_id=%s', (row['credential_id'],)).fetchone()
            if (not key or key['revoked_at'] is not None or row['authenticated_at'] is None
                    or key['account_id'] != row['account_id']
                    or not row['created_at'] <= row['authenticated_at'] <= now):
                raise AuthenticationError()
        return row, account

    @staticmethod
    def issue_session(cursor, control, now, account, credential=None, *, recovery=False):
        current = AuthStore.account(cursor,account['id'])
        if current['authority_epoch'] != account['authority_epoch'] or (recovery and credential is not None):
            raise AuthenticationError()
        if not recovery:
            key = cursor.execute('SELECT account_id,revoked_at FROM agentos.auth_passkeys WHERE credential_id=%s', (credential,)).fetchone()
            if not key or key['account_id'] != account['id'] or key['revoked_at'] is not None:
                raise AuthenticationError()
        ident, raw = uuid4(), secret()
        captures = [capture(cursor,'auth_sessions',id=ident),capture(cursor,'auth_session_evidence',session_id=ident)]
        cursor.execute('INSERT INTO agentos.auth_sessions '
            '(id,account_id,client,secret_hash,authority_epoch,created_at,last_seen_at,expires_at) VALUES(%s,%s,%s,%s,%s,%s,%s,%s)',
            (ident,account['id'],'recovery' if recovery else 'web',digest(raw),account['authority_epoch'],now,now,
             now+timedelta(minutes=5) if recovery else now+timedelta(hours=24)))
        cursor.execute('INSERT INTO agentos.auth_session_evidence VALUES(%s,%s,%s,%s)',
                       (ident,control['recovery_generation'],None if recovery else now,credential))
        return str(ident)+'.'+raw, ident, captures
