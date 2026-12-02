"""Invitation issue, redemption and revocation rules. No DB, network or psycopg."""

from dataclasses import asdict, replace
import hashlib
import inspect
from pathlib import Path
import subprocess
import sys
import unittest

from agentos import governance_catalog, governance_invitations as inv, ids

WORKSPACE = '00000000-0000-4000-8000-000000000001'
OTHER = '00000000-0000-4000-8000-000000000002'
ISSUER, ISSUER_PERSON = 'acct-issuer', 'person-issuer'
INVITEE, INVITEE_PERSON = 'acct-invitee', 'person-invitee'
CEILING = frozenset({'work.read', 'work.edit', 'project.read'})
ROLE = '00000000-0000-4000-8000-000000000003'
ADMIN_ROLE = '00000000-0000-4000-8000-000000000004'
NOW = 1_000_000
AUDIT_FIELDS = {'actor_account_id', 'person_id', 'workspace_id', 'invitation_id',
                'action', 'outcome', 'reason', 'recorded_at', 'schema'}


def role_version(capabilities, *, role_id=ROLE, version=1):
    """Build the same role body and digest as BootstrapIdentities.define_role."""
    values = sorted(governance_catalog.permissions(capabilities, custom=True))
    body = {'id': str(role_id), 'version': version, 'name': 'Test role',
            'permissions': values, 'builtin': False}
    return dict(body, digest=ids.content_digest(body))


WRITER_VERSION = role_version(['work.read', 'work.edit'], version=2)
ADMIN_VERSION = role_version(['work.read', 'identity.invite'], role_id=ADMIN_ROLE)


def issuer(workspace=WORKSPACE):
    return inv.Membership(workspace, ISSUER, ISSUER_PERSON, CEILING)


def clock(value=NOW):
    return lambda: value


class InvitationCase(unittest.TestCase):
    def setUp(self):
        self.secrets = []

    def issue(self, memberships=None, role=ROLE, role_version=WRITER_VERSION, **extra):
        result = inv.issue(workspace_id=WORKSPACE, issuer_account_id=ISSUER,
                           issuer_person_id=ISSUER_PERSON, role_id=role, clock=clock(),
                           role_version=role_version,
                           memberships=[issuer()] if memberships is None else memberships,
                           **extra)
        if result.secret:
            self.secrets.append(result.secret)
        self.assert_audit(result, 'issue', ISSUER, ISSUER_PERSON)
        return result

    def assert_refused(self, result, reason):
        self.assertFalse(result.ok)
        self.assertEqual(result.audit.reason, reason)
        self.assertEqual(result.audit.workspace_id, WORKSPACE)
        self.assertIsNone(result.audit.invitation_id)
        self.assertIsNone(result.invitation)
        self.assertIsNone(result.secret)

    def assert_audit(self, result, action, actor, person):
        audit = result.audit
        self.assertEqual(set(asdict(audit)), AUDIT_FIELDS)
        self.assertEqual((audit.action, audit.actor_account_id, audit.person_id),
                         ('invitation.' + action, actor, person))
        self.assertEqual(audit.outcome, 'succeeded' if result.ok else 'denied')
        self.assertEqual(audit.schema, 'agentos.governance.invitation_audit.v1')
        for secret in self.secrets:
            self.assertNotIn(secret, repr(audit))
            self.assertNotIn(secret, repr(result))
            self.assertNotIn(secret, repr(result.invitation))

    def redeem(self, invitation, *, workspace=WORKSPACE, person=INVITEE_PERSON,
               secret=None, memberships=None, cutover=True, now=NOW):
        request = inv.RedemptionRequest(workspace, INVITEE, person,
                                        self.secrets[-1] if secret is None else secret)
        result = inv.redeem(invitation, request, cutover_qualified=cutover, clock=clock(now),
                            memberships=[issuer()] if memberships is None else memberships)
        self.assert_audit(result, 'redeem', INVITEE, person)
        self.assertEqual(result.audit.workspace_id, workspace)
        self.assertEqual(result.audit.invitation_id, invitation.id)
        return result


class IssueTest(InvitationCase):
    def test_successful_issue_stores_only_the_sha256_commitment(self):
        result = self.issue()
        invitation = result.invitation
        self.assertTrue(result.ok)
        self.assertEqual(result.audit.reason, 'allowed')
        self.assertEqual(result.audit.invitation_id, invitation.id)
        self.assertEqual(invitation.secret_commitment,
                         'sha256:' + hashlib.sha256(result.secret.encode()).hexdigest())
        self.assertNotIn(result.secret, asdict(invitation).values())
        self.assertEqual((invitation.workspace_id, invitation.role_id, invitation.role_version),
                         (WORKSPACE, ROLE, WRITER_VERSION['version']))
        self.assertEqual((invitation.issued_at, invitation.expires_at), (NOW, NOW + 72 * 3600))
        self.assertIsNone(invitation.consumed_at)
        self.assertIsNone(invitation.revoked_at)
        self.assertEqual(self.issue(ttl_seconds=60).invitation.expires_at, NOW + 60)
        self.assert_refused(self.issue(ttl_seconds=0), 'invalid_ttl')

    def test_issue_refuses_an_issuer_without_current_membership(self):
        stale = [issuer(OTHER), inv.Membership(WORKSPACE, ISSUER, 'person-other', CEILING),
                 inv.Membership(WORKSPACE, 'acct-other', ISSUER_PERSON, CEILING)]
        for memberships in ([], stale):
            with self.subTest(memberships=memberships):
                result = self.issue(memberships)
                self.assertFalse(result.ok)
                self.assertEqual(result.audit.reason, 'issuer_not_member')
                self.assertEqual(result.audit.workspace_id, WORKSPACE)
                self.assertIsNone(result.audit.invitation_id)
                self.assertIsNone(result.invitation)
                self.assertIsNone(result.secret)

    def test_issue_refuses_a_role_above_the_issuer_grant_ceiling(self):
        self.assertNotIn('identity.invite', issuer().grant_ceiling)
        self.assertIn('identity.invite', ADMIN_VERSION['permissions'])
        self.assert_refused(self.issue(role=ADMIN_ROLE, role_version=ADMIN_VERSION),
                            'role_exceeds_issuer_ceiling')

    def test_caller_cannot_understate_a_role_to_pass_the_ceiling(self):
        self.assertNotIn('role_permissions', inspect.signature(inv.issue).parameters)
        for understated in ([], ['work.read']):
            with self.subTest(understated=understated), self.assertRaises(TypeError):
                self.issue(role=ADMIN_ROLE, role_version=ADMIN_VERSION,
                           role_permissions=understated)
        self.assert_refused(self.issue(role=ADMIN_ROLE, role_version=ADMIN_VERSION),
                            'role_exceeds_issuer_ceiling')

    def test_issue_refuses_a_missing_role_version(self):
        self.assert_refused(self.issue(role_version=None), 'unknown_role')

    def test_issue_refuses_a_role_version_for_a_different_role(self):
        for role in (ADMIN_ROLE, None, [ROLE]):
            with self.subTest(role=role):
                self.assert_refused(self.issue(role=role), 'unknown_role')

    def test_issue_refuses_an_invalid_role_version_number(self):
        for version in (0, -1, 1.5, '2', True, None):
            with self.subTest(version=version):
                self.assert_refused(self.issue(role_version=dict(WRITER_VERSION, version=version)),
                                    'unknown_role')

    def test_issue_validates_the_stored_permission_vocabulary(self):
        malformed = dict(WRITER_VERSION, permissions=['wildcard.*'])
        self.assert_refused(self.issue(role_version=malformed), 'role_exceeds_issuer_ceiling')

    def test_invalid_ttl_returns_a_refusal_audit_before_other_checks(self):
        for ttl in (0, -1, 1.5, '60', True, None):
            for memberships in (None, []):
                with self.subTest(ttl=ttl, memberships=memberships):
                    result = self.issue(memberships, role='role-missing', ttl_seconds=ttl)
                    self.assert_refused(result, 'invalid_ttl')


# Each mutation makes exactly one redemption rule fail, in documented order.
MUTATIONS = (
    ('cutover_not_qualified', lambda s: s.update(cutover=False)),
    ('revoked', lambda s: s.update(invitation=replace(s['invitation'], revoked_at=NOW - 1))),
    ('consumed', lambda s: s.update(invitation=replace(s['invitation'], consumed_at=NOW - 1))),
    ('expired', lambda s: s.update(now=NOW + 72 * 3600)),
    ('workspace_mismatch', lambda s: s.update(workspace=OTHER)),
    ('issuer_membership_stale', lambda s: s.update(
        memberships=[m for m in s['memberships'] if m != issuer()])),
    ('person_already_member', lambda s: s.update(memberships=s['memberships'] + [
        inv.Membership(WORKSPACE, 'acct-second', INVITEE_PERSON)])),
    ('secret_mismatch', lambda s: s.update(secret='not-the-secret')),
)


class RedeemTest(InvitationCase):
    def state(self, reasons):
        state = dict(invitation=self.issue().invitation, memberships=[issuer()])
        for reason, mutate in MUTATIONS:
            if reason in reasons:
                mutate(state)
        return state

    def test_valid_redemption_consumes_and_grants_membership(self):
        state = self.state(())
        result = self.redeem(**state)
        self.assertTrue(result.ok)
        self.assertEqual(result.audit.reason, 'allowed')
        self.assertEqual(result.invitation, replace(state['invitation'], consumed_at=NOW))
        self.assertEqual(result.grant, inv.MembershipGrant(
            WORKSPACE, ROLE, WRITER_VERSION['version'], INVITEE_PERSON))
        replay = self.redeem(result.invitation)
        self.assertEqual(replay.audit.reason, 'consumed')

    def test_redemption_grants_the_bound_version_after_a_new_version_is_defined(self):
        resolved = role_version(['work.read'], version=3)
        invitation = self.issue(role_version=resolved).invitation
        newer = role_version(['work.read', 'work.edit'], version=4)
        resolved.update(newer)
        result = self.redeem(invitation)
        self.assertTrue(result.ok)
        self.assertEqual(asdict(result.grant), {
            'workspace_id': WORKSPACE, 'role_id': ROLE, 'role_version': 3,
            'person_id': INVITEE_PERSON})

    def test_each_rule_refuses_with_its_own_reason(self):
        for reason, _ in MUTATIONS:
            with self.subTest(reason=reason):
                state = self.state({reason})
                result = self.redeem(**state)
                self.assertFalse(result.ok)
                self.assertEqual(result.audit.reason, reason)
                self.assertIsNone(result.grant)
                self.assertEqual(result.invitation, state['invitation'])
        self.assertEqual(len({r for r, _ in MUTATIONS}), 8)
        self.assertEqual(tuple(r for r, _ in MUTATIONS), inv.REDEEM_REFUSALS)

    def test_rules_are_checked_in_documented_order(self):
        reasons = [r for r, _ in MUTATIONS]
        for index, reason in enumerate(reasons):
            with self.subTest(reason=reason):
                self.assertEqual(self.redeem(**self.state(reasons[index:])).audit.reason, reason)

    def test_expiry_is_exclusive_of_the_deadline(self):
        invitation = self.issue(ttl_seconds=10).invitation
        self.assertTrue(self.redeem(invitation, now=NOW + 9).ok)
        self.assertEqual(self.redeem(invitation, now=NOW + 10).audit.reason, 'expired')


class RevokeTest(InvitationCase):
    def revoke(self, invitation):
        result = inv.revoke(invitation, actor_account_id=ISSUER,
                            actor_person_id=ISSUER_PERSON, clock=clock(NOW + 5))
        self.assert_audit(result, 'revoke', ISSUER, ISSUER_PERSON)
        self.assertEqual((result.audit.workspace_id, result.audit.invitation_id),
                         (WORKSPACE, invitation.id))
        return result

    def test_revoke_marks_unconsumed_invitation_and_is_idempotent(self):
        first = self.revoke(self.issue().invitation)
        self.assertTrue(first.ok)
        self.assertEqual((first.audit.reason, first.invitation.revoked_at), ('allowed', NOW + 5))
        again = self.revoke(first.invitation)
        self.assertTrue(again.ok)
        self.assertEqual(again.audit.reason, 'already_revoked')
        self.assertEqual(again.invitation, first.invitation)
        self.assertEqual(self.redeem(first.invitation).audit.reason, 'revoked')

    def test_revoke_refuses_a_consumed_invitation(self):
        consumed = self.redeem(self.issue().invitation).invitation
        result = self.revoke(consumed)
        self.assertFalse(result.ok)
        self.assertEqual(result.audit.reason, 'consumed')
        self.assertEqual(result.invitation, consumed)


class ImportTest(unittest.TestCase):
    def test_module_imports_without_psycopg(self):
        code = ("import sys; sys.modules['psycopg'] = None; "
                "import agentos.governance_invitations as m; "
                "assert callable(m.issue) and callable(m.redeem) and callable(m.revoke)")
        subprocess.run([sys.executable, '-c', code], check=True,
                       cwd=Path(__file__).resolve().parents[1])


if __name__ == '__main__':
    unittest.main()
