"""Closed action/permission vocabulary for the multi-user governance contract.

These defaults are authority, not request input. The initial evaluator is a
pure function; production admission remains closed until all plan gates pass.
"""

from dataclasses import dataclass
from types import MappingProxyType

VERSION = 1
KINDS = frozenset({'human', 'service', 'agent_workload'})
RISKS = ('low', 'medium', 'high', 'critical')
SCOPES = frozenset({'installation', 'workspace', 'project'})


@dataclass(frozen=True)
class Action:
    name: str
    scope: str
    risk: str
    kinds: frozenset[str] = KINDS
    reserved: bool = False
    break_glass: bool = False

    @property
    def quorum(self):
        return {'low': 0, 'medium': 0, 'high': 1, 'critical': 2}[self.risk]


def _actions():
    human = frozenset({'human'})
    result = []
    for scope, names in (
        ('project', 'project.read work.read evidence.read mission.read'),
        ('workspace', 'workspace.read identity.read group.read role.read policy.read'),
        ('installation', 'account.read'),
    ):
        result.extend(Action(name, scope, 'low') for name in names.split())
    for name in ('work.create', 'work.edit', 'work.comment', 'work.assign',
                 'work.subscribe', 'mission.submit', 'mission.cancel'):
        result.append(Action(name, 'project', 'medium'))
    for name in ('mission.execute', 'secret.use'):
        result.append(Action(name, 'project', 'high', break_glass=True))
    for name in ('mission.deliver', 'production.change', 'resource.destroy'):
        result.append(Action(name, 'project', 'critical', break_glass=True))
    for name in ('identity.invite', 'identity.revoke', 'identity.link',
                 'group.manage', 'role.define', 'role.bind', 'policy.manage',
                 'delegation.manage', 'delivery.grant', 'secret.manage'):
        result.append(Action(name, 'workspace', 'critical', human, break_glass=True))
    for name in ('workspace.transfer', 'break_glass.manage'):
        result.append(Action(name, 'workspace', 'critical', human, True, True))
    for name in ('account.recover', 'account.suspend', 'audit.signing.manage',
                 'audit.retention.manage', 'installation.manage'):
        result.append(Action(name, 'installation', 'critical', human, True))
    for name in ('audit.read', 'audit.verify'):
        result.append(Action(name, 'workspace', 'low'))
    result.append(Action('audit.export', 'workspace', 'high', break_glass=True))
    for name in ('approval.review', 'approval.security', 'approval.compliance'):
        result.append(Action(name, 'workspace', 'medium', human))
    return {item.name: item for item in result}


ACTIONS = MappingProxyType(_actions())
PERMISSIONS = frozenset(ACTIONS)
RESERVED_PERMISSIONS = frozenset(a.name for a in ACTIONS.values() if a.reserved)

# Credential ceremonies do not call the ordinary role evaluator. They have
# their own proof requirements and must still use the same audit envelope.
AUTH_EVENTS = frozenset({
    'auth.bootstrap', 'auth.login', 'auth.logout', 'auth.enroll',
    'auth.recover', 'auth.step_up', 'auth.refresh', 'auth.revoke',
    'auth.denied', 'auth.throttled', 'installation.recover',
})


def action(name):
    if type(name) is not str or name not in ACTIONS:
        raise ValueError('governance.unknown_action')
    return ACTIONS[name]


def permissions(value, *, custom=False):
    """Validate explicit capability sets; wildcards never grant authority."""
    if (type(value) is not list or any(type(p) is not str for p in value)
            or len(value) != len(set(value)) or not set(value) <= PERMISSIONS):
        raise ValueError('governance.unknown_permission')
    if custom and set(value) & RESERVED_PERMISSIONS:
        raise ValueError('governance.reserved_permission')
    return frozenset(value)
