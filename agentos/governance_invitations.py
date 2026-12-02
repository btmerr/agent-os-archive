"""Owner-issued workspace invitations as pure decisions over supplied facts.

Callers load memberships, role versions, canonical people and cutover
qualification from trusted storage; nothing here reads storage or the clock.
Every call returns an audit record, including refusals. The secret is
returned only once by issue and only its SHA-256 commitment is ever stored.
"""

from collections.abc import Mapping
from dataclasses import dataclass, field, replace
import hashlib
import hmac
import secrets
from uuid import uuid4

from . import governance_catalog as catalog

DEFAULT_TTL_SECONDS = 72 * 3600
AUDIT_SCHEMA = 'agentos.governance.invitation_audit.v1'
REDEEM_REFUSALS = ('cutover_not_qualified', 'revoked', 'consumed', 'expired',
                   'workspace_mismatch', 'issuer_membership_stale',
                   'person_already_member', 'secret_mismatch')


@dataclass(frozen=True)
class Membership:
    """A current workspace membership fact, as loaded by the caller."""
    workspace_id: str
    account_id: str
    person_id: str
    grant_ceiling: frozenset[str] = frozenset()


@dataclass(frozen=True)
class Invitation:
    id: str
    workspace_id: str
    issuer_account_id: str
    issuer_person_id: str
    role_id: str
    role_version: int
    secret_commitment: str
    issued_at: int
    expires_at: int
    consumed_at: int | None = None
    revoked_at: int | None = None


@dataclass(frozen=True)
class RedemptionRequest:
    """An invitee's claim; person_id is the caller-resolved canonical person."""
    workspace_id: str
    account_id: str
    person_id: str
    secret: str = field(repr=False)


@dataclass(frozen=True)
class MembershipGrant:
    workspace_id: str
    role_id: str
    role_version: int
    person_id: str


@dataclass(frozen=True)
class InvitationAudit:
    """Shaped on the governance audit event: actor, scope, action, outcome."""
    actor_account_id: str
    person_id: str
    workspace_id: str
    invitation_id: str | None
    action: str
    outcome: str
    reason: str
    recorded_at: int
    schema: str = AUDIT_SCHEMA


@dataclass(frozen=True)
class InvitationResult:
    audit: InvitationAudit
    invitation: Invitation | None = None
    grant: MembershipGrant | None = None
    secret: str | None = field(default=None, repr=False)

    @property
    def ok(self):
        return self.audit.outcome == 'succeeded'


def commitment(secret):
    return 'sha256:' + hashlib.sha256(secret.encode('utf-8')).hexdigest()


def _member(memberships, workspace_id, account_id, person_id):
    return next((m for m in memberships if (m.workspace_id, m.account_id, m.person_id)
                 == (workspace_id, account_id, person_id)), None)


def _audit(action, reason, *, actor, person, workspace, invitation_id, now, ok):
    return InvitationAudit(actor_account_id=actor, person_id=person, workspace_id=workspace,
                           invitation_id=invitation_id, action='invitation.' + action,
                           outcome='succeeded' if ok else 'denied', reason=reason,
                           recorded_at=now)


def _issue_refusal(membership, role_id, role_version):
    if membership is None:
        return 'issuer_not_member'
    if role_version is None or role_version['id'] != role_id:
        return 'unknown_role'
    if type(role_version['version']) is not int or role_version['version'] < 1:
        return 'unknown_role'
    try:
        granted = catalog.permissions(role_version['permissions'])
    except ValueError:
        return 'role_exceeds_issuer_ceiling'
    if not granted <= membership.grant_ceiling:
        return 'role_exceeds_issuer_ceiling'
    return None


def issue(*, workspace_id, issuer_account_id, issuer_person_id, role_id,
          role_version: Mapping | None,
          memberships, clock, ttl_seconds=DEFAULT_TTL_SECONDS):
    """Issue within the ceiling using a trusted governance_role_versions row or None.

    The caller resolves this mapping from storage, including id, version and
    permissions; the inviter's request supplies no permissions.
    """
    reason = None if type(ttl_seconds) is int and ttl_seconds > 0 else 'invalid_ttl'
    now = clock()
    reason = reason or _issue_refusal(
        _member(memberships, workspace_id, issuer_account_id, issuer_person_id),
        role_id, role_version)
    invitation = secret = None
    if reason is None:
        secret = secrets.token_urlsafe(32)
        invitation = Invitation(
            id=str(uuid4()), workspace_id=workspace_id, issuer_account_id=issuer_account_id,
            issuer_person_id=issuer_person_id, role_id=role_id, role_version=role_version['version'],
            secret_commitment=commitment(secret), issued_at=now, expires_at=now + ttl_seconds)
    audit = _audit('issue', reason or 'allowed', actor=issuer_account_id,
                   person=issuer_person_id, workspace=workspace_id,
                   invitation_id=invitation and invitation.id, now=now, ok=reason is None)
    return InvitationResult(audit, invitation, secret=secret)


def _redeem_refusal(invitation, request, memberships, cutover_qualified, now):
    checks = (
        lambda: not cutover_qualified,
        lambda: invitation.revoked_at is not None,
        lambda: invitation.consumed_at is not None,
        lambda: now >= invitation.expires_at,
        lambda: request.workspace_id != invitation.workspace_id,
        lambda: _member(memberships, invitation.workspace_id, invitation.issuer_account_id,
                        invitation.issuer_person_id) is None,
        lambda: any(m.workspace_id == invitation.workspace_id
                    and m.person_id == request.person_id for m in memberships),
        lambda: not hmac.compare_digest(commitment(request.secret),
                                        invitation.secret_commitment),
    )
    return next((reason for reason, failed in zip(REDEEM_REFUSALS, checks) if failed()), None)


def redeem(invitation, request, *, memberships, cutover_qualified, clock):
    """Consume an invitation for the requester, or refuse with one reason code."""
    now = clock()
    reason = _redeem_refusal(invitation, request, memberships, cutover_qualified, now)
    grant = None
    if reason is None:
        invitation = replace(invitation, consumed_at=now)
        grant = MembershipGrant(invitation.workspace_id, invitation.role_id,
                                invitation.role_version, request.person_id)
    audit = _audit('redeem', reason or 'allowed', actor=request.account_id,
                   person=request.person_id, workspace=request.workspace_id,
                   invitation_id=invitation.id, now=now, ok=reason is None)
    return InvitationResult(audit, invitation, grant)


def revoke(invitation, *, actor_account_id, actor_person_id, clock):
    """Revoke an unconsumed invitation; revoking a revoked one is a no-op."""
    now = clock()
    reason = 'allowed'
    if invitation.revoked_at is not None:
        reason = 'already_revoked'
    elif invitation.consumed_at is not None:
        reason = 'consumed'
    else:
        invitation = replace(invitation, revoked_at=now)
    audit = _audit('revoke', reason, actor=actor_account_id, person=actor_person_id,
                   workspace=invitation.workspace_id, invitation_id=invitation.id,
                   now=now, ok=reason != 'consumed')
    return InvitationResult(audit, invitation)
