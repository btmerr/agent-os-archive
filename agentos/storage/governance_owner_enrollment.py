"""Exchange host-issued bootstrap authority once; never infer an HTTP owner."""

import hmac
from uuid import uuid4
from agentos import governance_webauthn as webauthn
from .governance_auth_store import AuthStore, token, digest
from .governance_auth_challenges import create
from .governance_rows import capture


class OwnerEnrollment(AuthStore):
    kind = 'bootstrap'

    def exchange(self, value, client_context):
        request = uuid4()
        purpose = 'bootstrap' if self.kind=='bootstrap' else 'recover'
        self.reserve_attempt(client_context,purpose,request)
        try:
            ident,raw = token(value)
            with self.transaction() as (cursor,control,now):
                grant = cursor.execute('SELECT * FROM agentos.auth_enrollment_grants WHERE id=%s FOR UPDATE',(ident,)).fetchone()
                owner = cursor.execute('SELECT account_id,ready FROM agentos.auth_owner_setup').fetchone()
                closed = cursor.execute('SELECT bootstrap_closed FROM agentos.auth_settings').fetchone()['bootstrap_closed']
                if (not grant or not owner or not owner['ready'] or (closed and self.kind=='bootstrap')
                        or grant['kind']!=self.kind or grant['account_id']!=owner['account_id']
                        or grant['consumed_at'] is not None or grant['revoked_at'] is not None
                        or grant['generation']!=control['recovery_generation'] or not grant['created_at']<=now<grant['expires_at']
                        or not hmac.compare_digest(bytes(grant['token_hash']),digest(raw))):
                    raise webauthn.AuthenticationError()
                account = self.account(cursor,grant['account_id'],enrollment=True)
                if account['status']!='enrollment':
                    raise webauthn.AuthenticationError()
                prior = capture(cursor,'auth_enrollment_grants',id=ident)
                ticket,challenge = create(cursor,control,now,purpose=purpose,account=account,enrollment_grant=ident,owner_recovery=self.kind=='recovery')
                cursor.execute('UPDATE agentos.auth_enrollment_grants SET consumed_at=%s,challenge_id=%s WHERE id=%s',(now,ticket['id'],ident))
                options = webauthn.registration_options(ticket.pop('rp'),account['id'],ticket['challenge'])
                self.record(cursor,control,request,purpose,'auth.challenge',[prior,challenge],subject=account['id'],outcome='started')
            return ticket,options
        except webauthn.AuthenticationError:
            self.denied(request,purpose)
            raise


class OwnerRecoveryEnrollment(OwnerEnrollment):
    kind = 'recovery'

    def transaction(self):
        return self._transaction(recovering=True)

    def finish(self, ticket, response, client_context):
        import psycopg
        from . import governance_auth_challenges as challenges
        from .governance_auth_sessions import prepare_codes,store_codes
        request = uuid4()
        self.reserve_attempt(client_context,'recover',request)
        try:
            with self.transaction() as (cursor,control,now):
                before,account,rp = challenges.current(cursor,control,now,ticket,purposes=('recover',))
            verified = webauthn.register(rp,response,ticket['challenge'])
            prepared = prepare_codes()
            with self.transaction() as (cursor,control,now):
                row,account,_ = challenges.current(cursor,control,now,ticket,purposes=('recover',))
                if row!=before or account['status']!='enrollment':
                    raise webauthn.AuthenticationError()
                from uuid import UUID
                grant = UUID(row['binding']['enrollment_grant'])
                changes = [challenges.consume(cursor,row,now),capture(cursor,'auth_enrollment_grants',id=grant),
                           capture(cursor,'auth_passkeys',credential_id=verified.credential_id)]
                cursor.execute('UPDATE agentos.auth_enrollment_grants SET finished_at=%s WHERE id=%s',(now,grant))
                cursor.execute('INSERT INTO agentos.auth_passkeys(credential_id,account_id,public_key,sign_count,backup_eligible,backed_up) VALUES(%s,%s,%s,%s,%s,%s)',
                    (verified.credential_id,account['id'],verified.public_key,verified.sign_count,verified.backup_eligible,verified.backed_up))
                codes,extra = store_codes(cursor,account['id'],prepared)
                self.record(cursor,control,request,'recover','auth.register',[*changes,*extra],subject=account['id'])
            return dict(session=None,recovery_codes=codes,recovery_required=True)
        except (webauthn.AuthenticationError,psycopg.errors.UniqueViolation):
            challenges.reject(self,ticket,request,purposes=('recover',),purpose='recover')
