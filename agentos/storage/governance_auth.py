"""Passkey ceremonies on staged identity storage; no public admission switch."""

from datetime import timedelta
from uuid import uuid4

from agentos import governance_webauthn as webauthn
from .governance_auth_store import AuthStore
from . import governance_auth_challenges as challenges
from .governance_auth_sessions import prepare_codes, store_codes, revoke_account
from .governance_rows import capture


class Passkeys(AuthStore):
    def begin_login(self, client_context):
        request = uuid4()
        self.reserve_attempt(client_context,'login',request)
        with self.transaction() as (cursor,control,now):
            ticket, prior = challenges.create(cursor,control,now,purpose='login')
            options = webauthn.authentication_options(ticket.pop('rp'),ticket['challenge'])
            self.record(cursor,control,request,'login','auth.challenge',[prior],outcome='started')
        return ticket, options

    def stage_bootstrap(self, account_id, client_context):
        """Host-only first-account enrollment. Never register as an HTTP action."""
        request = uuid4()
        self.reserve_attempt(client_context,'bootstrap',request)
        try:
            return self._stage_bootstrap(account_id,request)
        except webauthn.AuthenticationError:
            self.denied(request,'bootstrap')
            raise

    def _stage_bootstrap(self, account_id, request):
        with self.transaction() as (cursor,control,now):
            if control['schema_version']>=4:
                raise webauthn.AuthenticationError()
            settings = cursor.execute('SELECT bootstrap_closed FROM agentos.auth_settings').fetchone()
            if settings['bootstrap_closed'] or cursor.execute("SELECT 1 FROM agentos.auth_accounts WHERE status='active' LIMIT 1").fetchone():
                raise webauthn.AuthenticationError()
            account = self.account(cursor,account_id,enrollment=True)
            if account['status'] != 'enrollment':
                raise webauthn.AuthenticationError()
            ticket, prior = challenges.create(cursor,control,now,purpose='bootstrap',account=account)
            options = webauthn.registration_options(ticket.pop('rp'),account_id,ticket['challenge'])
            self.record(cursor,control,request,'bootstrap','auth.challenge',[prior],subject=account_id,outcome='started')
        return ticket, options

    def begin_add(self, session_token, client_context, *, recovery=False):
        purpose, request = 'recover' if recovery else 'enroll', uuid4()
        self.reserve_attempt(client_context,purpose,request)
        try:
            return self._begin_add(session_token,purpose,request,recovery)
        except webauthn.AuthenticationError:
            self.denied(request,purpose)
            raise

    def _begin_add(self, session_token, purpose, request, recovery):
        with self.transaction() as (cursor,control,now):
            session, account = self.session(cursor,control,now,session_token,recovery=recovery)
            if not recovery and now >= session['authenticated_at']+timedelta(minutes=15):
                raise webauthn.AuthenticationError()
            ticket, prior = challenges.create(cursor,control,now,purpose=purpose,account=account,session=session['id'])
            excluded = [bytes(row['credential_id']) for row in cursor.execute('SELECT credential_id FROM agentos.auth_passkeys WHERE account_id=%s', (account['id'],))]
            options = webauthn.registration_options(ticket.pop('rp'),account['id'],ticket['challenge'],exclude=excluded)
            self.record(cursor,control,request,purpose,'auth.challenge',[prior],actor=None if recovery else account['id'],
                        subject=account['id'],session=session['id'],outcome='started')
        return ticket, options

    def finish_registration(self, ticket, response, client_context, *, session_token=None):
        import psycopg
        request = uuid4()
        self.reserve_attempt(client_context,'enroll',request)
        purposes = ('bootstrap','enroll','recover')
        try:
            with self.transaction() as (cursor,control,now):
                snapshot, account, rp = challenges.current(cursor,control,now,ticket,purposes=purposes,session_token=session_token)
            verified = webauthn.register(rp,response,ticket['challenge'])
            prepared = prepare_codes() if snapshot['purpose'] in ('bootstrap','recover') else []
            with self.transaction() as (cursor,control,now):
                row, account, _ = challenges.current(cursor,control,now,ticket,purposes=purposes,session_token=session_token)
                if row != snapshot:
                    raise webauthn.AuthenticationError()
                changes = []
                if row['purpose'] in ('recover','enroll'):
                    # Capture the challenge once through account revocation below.
                    changes.extend(revoke_account(cursor,account['id'],now,credentials=row['purpose']=='recover'))
                    cursor.execute('UPDATE agentos.auth_challenges SET consumed_at=%s WHERE id=%s', (now,row['id']))
                    account = self.account(cursor,account['id'])
                else:
                    changes.append(challenges.consume(cursor,row,now))
                if row['purpose']=='bootstrap':
                    changes.extend([capture(cursor,'auth_accounts',id=account['id']),capture(cursor,'auth_settings',singleton=True)])
                    if control['schema_version']>=4:
                        from uuid import UUID
                        grant = UUID(row['binding']['enrollment_grant'])
                        changes.append(capture(cursor,'auth_enrollment_grants',id=grant))
                        cursor.execute('UPDATE agentos.auth_enrollment_grants SET finished_at=%s WHERE id=%s',(now,grant))
                    cursor.execute("UPDATE agentos.auth_accounts SET status='active',version=version+1 WHERE id=%s", (account['id'],))
                    cursor.execute('UPDATE agentos.auth_settings SET bootstrap_closed=true WHERE singleton')
                changes.append(capture(cursor,'auth_passkeys',credential_id=verified.credential_id))
                cursor.execute('INSERT INTO agentos.auth_passkeys(credential_id,account_id,public_key,sign_count,backup_eligible,backed_up) '
                    'VALUES(%s,%s,%s,%s,%s,%s)', (verified.credential_id,account['id'],verified.public_key,
                                              verified.sign_count,verified.backup_eligible,verified.backed_up))
                codes, code_changes = store_codes(cursor,account['id'],prepared)
                value, session_id, session_changes = self.issue_session(cursor,control,now,account,verified.credential_id)
                self.record(cursor,control,request,row['purpose'],'auth.register',[*changes,*code_changes,*session_changes],
                            actor=account['id'],subject=account['id'],session=session_id)
            return dict(session=value,recovery_codes=codes)
        except (webauthn.AuthenticationError,psycopg.errors.UniqueViolation):
            challenges.reject(self,ticket,request,purposes=purposes,purpose='enroll',session_token=session_token)

    def finish_login(self, ticket, response, client_context):
        request = uuid4()
        self.reserve_attempt(client_context,'login',request)
        reason = 'authentication_failed'
        try:
            ident = webauthn.credential_id(response)
            with self.transaction() as (cursor,control,now):
                snapshot, _, rp = challenges.current(cursor,control,now,ticket,purposes=('login',))
                stored = cursor.execute('SELECT * FROM agentos.auth_passkeys WHERE credential_id=%s FOR UPDATE', (ident,)).fetchone()
                if not stored or stored['revoked_at'] is not None:
                    raise webauthn.AuthenticationError()
                account = self.account(cursor,stored['account_id'])
            key = webauthn.Passkey(ident,bytes(stored['public_key']),stored['sign_count'],stored['backup_eligible'],stored['backed_up'])
            verified = webauthn.authenticate(rp,response,ticket['challenge'],account=account['id'],stored=key)
            if verified['counter_risk']:
                reason = 'counter_risk'
                raise webauthn.AuthenticationError(reason)
            with self.transaction() as (cursor,control,now):
                row, _, _ = challenges.current(cursor,control,now,ticket,purposes=('login',))
                current = cursor.execute('SELECT * FROM agentos.auth_passkeys WHERE credential_id=%s FOR UPDATE', (ident,)).fetchone()
                current_account = self.account(cursor,account['id'])
                if row != snapshot or current != stored or current_account != account:
                    raise webauthn.AuthenticationError()
                changes = [challenges.consume(cursor,row,now),capture(cursor,'auth_passkeys',credential_id=ident)]
                cursor.execute('UPDATE agentos.auth_passkeys SET sign_count=%s,backed_up=%s WHERE credential_id=%s',
                               (verified['sign_count'],verified['backed_up'],ident))
                value, session_id, session_changes = self.issue_session(cursor,control,now,account,ident)
                self.record(cursor,control,request,'login','auth.login',[*changes,*session_changes],
                            actor=account['id'],subject=account['id'],session=session_id)
            return value
        except webauthn.AuthenticationError:
            challenges.reject(self,ticket,request,purposes=('login',),purpose='login',reason=reason)
