"""Single-use recovery proof grants only a five-minute credential-recovery session."""

import hmac
from uuid import uuid4

from agentos.governance_webauthn import AuthenticationError
from .governance_auth_store import AuthStore, token
from .governance_auth_sessions import recovery_verifier
from .governance_rows import capture


class RecoveryCodes(AuthStore):
    def consume(self, value, client_context):
        request = uuid4()
        self.reserve_attempt(client_context,'recover',request)
        try:
            ident, raw = token(value)
            with self.transaction() as (cursor,control,now):
                before = cursor.execute('SELECT * FROM agentos.auth_recovery_codes WHERE id=%s FOR UPDATE', (ident,)).fetchone()
                if not before or before['consumed_at'] is not None or before['revoked_at'] is not None:
                    raise AuthenticationError()
                self.account(cursor,before['account_id'])
            computed = recovery_verifier(raw,before['salt'])
            if not hmac.compare_digest(computed,bytes(before['verifier'])):
                raise AuthenticationError()
            with self.transaction() as (cursor,control,now):
                current = cursor.execute('SELECT * FROM agentos.auth_recovery_codes WHERE id=%s FOR UPDATE', (ident,)).fetchone()
                if current != before:
                    raise AuthenticationError()
                account = self.account(cursor,current['account_id'])
                changes = [capture(cursor,'auth_recovery_codes',id=ident)]
                cursor.execute('UPDATE agentos.auth_recovery_codes SET consumed_at=%s WHERE id=%s', (now,ident))
                session, session_id, extra = self.issue_session(cursor,control,now,account,recovery=True)
                self.record(cursor,control,request,'recover','auth.recovery',[*changes,*extra],
                            subject=account['id'],session=session_id)
            return session
        except AuthenticationError:
            self.denied(request,'recover')
            raise
