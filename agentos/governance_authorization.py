"""Pure authorization decisions over current, trusted authority snapshots.

No I/O, credentials, role inference, effect dispatch, or legacy-mode bypass.
Allow means the snapshot permits the action; the consuming transaction must
still bind current versions, audit intent and effect preconditions atomically.
"""

from . import governance_contracts as contracts
from .governance_catalog import RISKS, action as descriptor


def _requirements(action, context):
    risk, quorum = action.risk, action.quorum
    capabilities = set()
    break_glass = action.break_glass
    denied = False
    for layer in context['policies']:
        denied = denied or action.name in layer['denied_actions']
        for rule in layer['rules']:
            if rule['action'] != action.name:
                continue
            risk = max((risk, rule['risk']), key=RISKS.index)
            quorum = max(quorum, rule['quorum'])
            capabilities.update(rule['required_capabilities'])
            break_glass = break_glass and rule['break_glass']
    if risk == 'critical':
        capabilities.add('approval.security')
    if quorum:
        capabilities.add('approval.review')
    quorum = max(quorum, len(capabilities - {'approval.review'}))
    return risk, quorum, sorted(capabilities), break_glass, denied


def _denial(subject, action, resource, context, denied):
    if subject['id'] != context['principal_id']:
        return 'principal_mismatch'
    if not subject['active']:
        return 'principal_revoked'
    if subject['kind'] not in action.kinds:
        return 'principal_kind_forbidden'
    if subject['workspace_id'] != resource['workspace_id']:
        return 'workspace_forbidden'
    if context['workspace_id'] != resource['workspace_id']:
        return 'workspace_forbidden'
    if context['project_id'] != resource['project_id']:
        return 'project_forbidden'
    if resource['scope'] != action.scope:
        return 'resource_scope_mismatch'
    if context['action'] != action.name or context['resource_digest'] != contracts.fingerprint(resource):
        return 'authority_target_mismatch'
    if subject['authority_epoch'] != context['authority_epoch']:
        return 'authority_revoked'
    if context['now'] >= context['expires_at']:
        return 'authority_expired'
    if denied:
        return 'policy_denied'
    if action.name not in context['permissions']:
        return 'permission_missing'
    return None


def authorize(subject, action, resource, context):
    """Return one typed verdict; malformed/unknown contracts raise ValueError.

    Callers must treat validation errors as denial, never as legacy fallback.
    Approval/step-up obligations cannot supply a missing base permission.
    """
    subject = contracts.subject(subject)
    action = descriptor(action)
    resource = contracts.resource(resource)
    context = contracts.context(context)
    risk, quorum, capabilities, break_glass, denied = _requirements(action, context)
    seconds = {'low': 0, 'medium': 0, 'high': 3600, 'critical': 900}[risk]
    reason = _denial(subject, action, resource, context, denied)
    result = 'deny' if reason else 'allow'
    if not reason and seconds:
        when = subject['authenticated_at']
        fresh = (subject['kind'] == 'human' and when is not None
                 and 0 <= context['now'] - when < seconds
                 and subject['assertion_digest'] == context['action_digest'])
        if not fresh:
            result, reason = 'require_step_up', 'human_sponsor_required' if subject['kind'] != 'human' else 'step_up_required'
    if result == 'allow' and quorum:
        result, reason = 'require_approval', 'approval_required'
    policy_digest = contracts.fingerprint(context['policies'])
    evaluation_digest = contracts.fingerprint(dict(subject=subject, action=action.name,
                                                   resource=resource, context=context))
    return contracts.decision(dict(
        schema='agentos.governance.decision.v1', result=result,
        reason='governance.' + (reason or 'allowed'), action=action.name, risk=risk,
        quorum=quorum, required_capabilities=capabilities, step_up_seconds=seconds,
        break_glass=break_glass and result != 'deny', action_digest=context['action_digest'],
        policy_digest=policy_digest, evaluation_digest=evaluation_digest))


def can_grant(context, requested_permissions, *, custom_role=False):
    """Check ceilings after authorizing the role/membership mutation itself.

    This predicate alone never authorizes an assignment or satisfies approval.
    """
    from .governance_catalog import permissions
    context = contracts.context(context)
    requested = permissions(requested_permissions, custom=custom_role)
    return (context['now'] < context['expires_at']
            and requested <= set(context['grantable_permissions']))
