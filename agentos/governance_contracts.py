"""Strict, versioned wire contracts. Validation never authenticates a caller.

Only trusted identity/authority loaders may supply evaluator snapshots. HTTP
actor, role, membership and delegation claims are not such snapshots.
"""

from copy import deepcopy
import re
from uuid import UUID

from .governance_catalog import KINDS, RISKS, SCOPES, action, permissions
from .ids import content_digest

DIGEST = re.compile(r'sha256:[0-9a-f]{64}\Z')


def require(condition, code='invalid_contract'):
    if not condition:
        raise ValueError('governance.' + code)


def record(value, schema, fields):
    require(type(value) is dict and set(value) == {'schema', *fields})
    require(value['schema'] == 'agentos.governance.' + schema + '.v1', 'unsupported_schema')
    return value


def identity(value, *, nullable=False):
    if nullable and value is None:
        return
    require(type(value) is str, 'invalid_identity')
    try:
        require(str(UUID(value)) == value, 'invalid_identity')
    except (ValueError, AttributeError):
        raise ValueError('governance.invalid_identity') from None


def integer(value, *, minimum=0):
    require(type(value) is int and value >= minimum)


def digest(value, *, nullable=False):
    require(nullable and value is None or type(value) is str and DIGEST.fullmatch(value))


def identifier(value):
    require(type(value) is str and bool(re.fullmatch(r'[A-Za-z0-9_.:/-]{1,256}', value)))


def subject(value):
    record(value, 'subject', ('id', 'workspace_id', 'person_id', 'kind', 'active',
                             'authority_epoch', 'authenticated_at', 'assertion_digest',
                             'initiating_people'))
    identity(value['id'])
    identity(value['workspace_id'], nullable=True)
    require(type(value['kind']) is str and value['kind'] in KINDS, 'unknown_principal_kind')
    require(type(value['active']) is bool)
    integer(value['authority_epoch'])
    if value['kind'] == 'human':
        identity(value['person_id'])
    else:
        require(value['person_id'] is None, 'machine_is_not_person')
        require(value['authenticated_at'] is None and value['assertion_digest'] is None,
                'machine_is_not_person')
    if value['authenticated_at'] is not None:
        integer(value['authenticated_at'])
    digest(value['assertion_digest'], nullable=True)
    require(type(value['initiating_people']) is list and len(value['initiating_people']) <= 32)
    for person in value['initiating_people']:
        identity(person)
    require(len(value['initiating_people']) == len(set(value['initiating_people'])))
    return deepcopy(value)


def resource(value):
    record(value, 'resource', ('id', 'scope', 'workspace_id', 'project_id', 'version', 'digest'))
    identifier(value['id'])
    require(type(value['scope']) is str and value['scope'] in SCOPES)
    identity(value['workspace_id'], nullable=value['scope'] == 'installation')
    identity(value['project_id'], nullable=value['scope'] != 'project')
    if value['scope'] == 'installation':
        require(value['workspace_id'] is None)
    if value['scope'] != 'project':
        require(value['project_id'] is None)
    integer(value['version'])
    digest(value['digest'])
    return deepcopy(value)


def rule(value):
    require(type(value) is dict and set(value) == {
        'action', 'risk', 'quorum', 'required_capabilities', 'break_glass'})
    base = action(value['action'])
    require(type(value['risk']) is str and value['risk'] in RISKS)
    require(RISKS.index(value['risk']) >= RISKS.index(base.risk), 'policy_floor')
    integer(value['quorum'])
    floor = {'low': 0, 'medium': 0, 'high': 1, 'critical': 2}[value['risk']]
    require(floor <= value['quorum'] <= 16, 'policy_floor')
    capabilities = approval_capabilities(value['required_capabilities'])
    require(not (capabilities or value['quorum']) or value['risk'] in ('high', 'critical'),
            'approval_risk_required')
    require(type(value['break_glass']) is bool)
    require(not value['break_glass'] or base.break_glass, 'policy_floor')
    return deepcopy(value)


def policy(value):
    record(value, 'policy', ('scope', 'workspace_id', 'project_id', 'version', 'denied_actions', 'rules'))
    require(type(value['scope']) is str and value['scope'] in SCOPES)
    identity(value['workspace_id'], nullable=value['scope'] == 'installation')
    identity(value['project_id'], nullable=value['scope'] != 'project')
    require(value['scope'] != 'installation' or value['workspace_id'] is None)
    require(value['scope'] == 'project' or value['project_id'] is None)
    integer(value['version'], minimum=1)
    permissions(value['denied_actions'])
    require(type(value['rules']) is list and len(value['rules']) <= 256)
    rules = [rule(item) for item in value['rules']]
    require(len({r['action'] for r in rules}) == len(rules), 'duplicate_policy_rule')
    return deepcopy(value)


def context(value):
    record(value, 'context', ('principal_id', 'workspace_id', 'project_id', 'permissions', 'grantable_permissions',
                             'authority_epoch', 'authority_version', 'expires_at', 'now',
                             'action', 'action_digest', 'resource_digest', 'policies'))
    identity(value['principal_id'])
    identity(value['workspace_id'], nullable=True)
    identity(value['project_id'], nullable=True)
    require(value['project_id'] is None or value['workspace_id'] is not None)
    permissions(value['permissions'])
    permissions(value['grantable_permissions'])
    for field in ('authority_epoch', 'authority_version', 'expires_at', 'now'):
        integer(value[field])
    digest(value['action_digest'])
    digest(value['resource_digest'])
    action(value['action'])
    require(type(value['policies']) is list and 1 <= len(value['policies']) <= 3)
    layers = [policy(p) for p in value['policies']]
    scopes = [p['scope'] for p in layers]
    expected = ['installation']
    if value['workspace_id'] is not None:
        expected.append('workspace')
    if value['project_id'] is not None:
        expected.append('project')
    require(scopes == expected, 'policy_layers_missing')
    for layer in layers:
        if layer['scope'] != 'installation':
            require(layer['workspace_id'] == value['workspace_id'], 'policy_scope_mismatch')
        if layer['scope'] == 'project':
            require(layer['project_id'] == value['project_id'], 'policy_scope_mismatch')
    return deepcopy(value)


def decision(value):
    record(value, 'decision', ('result', 'reason', 'action', 'risk', 'quorum',
                              'required_capabilities', 'step_up_seconds', 'break_glass',
                              'action_digest', 'policy_digest', 'evaluation_digest'))
    require(value['result'] in ('allow', 'deny', 'require_approval', 'require_step_up'))
    identifier(value['reason'])
    base = action(value['action'])
    require(value['risk'] in RISKS)
    require(RISKS.index(value['risk']) >= RISKS.index(base.risk), 'policy_floor')
    integer(value['quorum'])
    floor = {'low': 0, 'medium': 0, 'high': 1, 'critical': 2}[value['risk']]
    require(floor <= value['quorum'] <= 16, 'policy_floor')
    capabilities = approval_capabilities(value['required_capabilities'])
    require(value['risk'] != 'critical' or 'approval.security' in capabilities, 'policy_floor')
    require(value['quorum'] >= len(capabilities - {'approval.review'}), 'policy_floor')
    require(not (capabilities or value['quorum']) or value['risk'] in ('high', 'critical'),
            'approval_risk_required')
    integer(value['step_up_seconds'])
    freshness = {'low': 0, 'medium': 0, 'high': 3600, 'critical': 900}[value['risk']]
    require(value['step_up_seconds'] == freshness, 'step_up_floor')
    require(value['result'] != 'allow' or not (value['quorum'] or capabilities or freshness),
            'unsatisfied_obligations')
    require(value['result'] != 'require_approval' or value['quorum'] > 0)
    require(value['result'] != 'require_step_up' or freshness > 0)
    require(type(value['break_glass']) is bool)
    require(not value['break_glass'] or base.break_glass and value['result'] != 'deny', 'policy_floor')
    for field in ('action_digest', 'policy_digest', 'evaluation_digest'):
        digest(value[field])
    return deepcopy(value)


def approval(value):
    record(value, 'approval', ('id', 'action', 'risk', 'action_digest', 'policy_digest', 'resource',
                              'requester', 'executor_people', 'quorum',
                              'required_capabilities', 'created_at', 'expires_at'))
    identity(value['id'])
    base = action(value['action'])
    require(value['risk'] in ('high', 'critical'))
    require(RISKS.index(value['risk']) >= RISKS.index(base.risk), 'policy_floor')
    digest(value['action_digest'])
    digest(value['policy_digest'])
    resource(value['resource'])
    require(value['resource']['scope'] == base.scope)
    subject(value['requester'])
    require(value['requester']['workspace_id'] == value['resource']['workspace_id'])
    require(type(value['executor_people']) is list)
    for person in value['executor_people']:
        identity(person)
    require(len(value['executor_people']) == len(set(value['executor_people'])))
    integer(value['quorum'], minimum=2 if value['risk'] == 'critical' else 1)
    require(value['quorum'] <= 16)
    capabilities = approval_capabilities(value['required_capabilities'])
    require(value['risk'] != 'critical' or 'approval.security' in capabilities, 'policy_floor')
    integer(value['created_at'])
    integer(value['expires_at'])
    maximum = 3600 if value['risk'] == 'critical' else 86400
    require(0 < value['expires_at'] - value['created_at'] <= maximum, 'approval_lifetime')
    return deepcopy(value)


def approval_capabilities(value):
    capabilities = permissions(value)
    require(capabilities <= {'approval.review', 'approval.security', 'approval.compliance'})
    return capabilities


def fingerprint(value):
    """Hash only a validated contract; never use this to bless arbitrary JSON."""
    return content_digest(value)
