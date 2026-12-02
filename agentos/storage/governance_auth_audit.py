"""Closed authentication audit fields; no assertions, secrets or exception text."""

from uuid import UUID

SCHEMA = 'agentos.governance.authentication_event.v1'
OPERATIONS = frozenset({'auth.challenge','auth.register','auth.login','auth.denied',
                       'auth.session','auth.logout','auth.recovery','auth.rate','auth.credential_revoke'})
FIELDS = {'request_id','actor_account_id','subject_account_id','session_id','purpose','outcome','reason'}


def validate(value):
    if type(value) is not dict or set(value) != FIELDS:
        raise ValueError('governance.invalid_auth_audit')
    for key in ('request_id','actor_account_id','subject_account_id','session_id'):
        ident = value[key]
        if ident is None and key != 'request_id':
            continue
        if type(ident) is not str or str(UUID(ident)) != ident:
            raise ValueError('governance.invalid_auth_audit')
    if (value['purpose'] not in ('bootstrap','login','enroll','recover','step_up','session','logout','revoke')
            or value['outcome'] not in ('succeeded','denied','started')
            or value['reason'] not in (None,'authentication_failed','rate_limited','counter_risk')):
        raise ValueError('governance.invalid_auth_audit')
    return value


def detail(request_id, purpose, *, actor=None, subject=None, session=None, outcome='succeeded', reason=None):
    return validate(dict(request_id=str(request_id),purpose=purpose,
        actor_account_id=str(actor) if actor else None, subject_account_id=str(subject) if subject else None,
        session_id=str(session) if session else None, outcome=outcome,reason=reason))
