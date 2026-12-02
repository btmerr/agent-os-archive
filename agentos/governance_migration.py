"""Fail-closed multi-user admission contract; no mode or grant is changed here.

A release controller must supply its own expected code/contract binding and
verified proof receipts. Request bodies cannot act as proof or choose a mode.
"""

from copy import deepcopy
import re

from . import governance_contracts as c

GATES = frozenset({
    'identity', 'authentication', 'authorization_reads', 'authorization_writes',
    'privileged_approvals', 'workload_delegation', 'audit_capture', 'audit_proof',
    'recovery', 'legacy_retirement',
})
SURFACES = frozenset({'web', 'cli', 'mcp', 'ios', 'push', 'worker'})


def state(value):
    c.record(value, 'migration', ('mode', 'candidate_commit', 'contract_digest',
                                  'verified_gates', 'verified_surfaces'))
    c.require(value['mode'] in ('legacy', 'shadow', 'enforced'), 'unknown_mode')
    c.require(type(value['candidate_commit']) is str
              and re.fullmatch('[0-9a-f]{40}', value['candidate_commit']))
    c.digest(value['contract_digest'])
    for field, vocabulary in (('verified_gates', GATES), ('verified_surfaces', SURFACES)):
        values = value[field]
        c.require(type(values) is list and all(type(v) is str for v in values))
        c.require(len(values) == len(set(values)) and set(values) <= vocabulary, 'unknown_gate')
    return deepcopy(value)


def admission(value, *, expected_commit, expected_contract_digest):
    """Only exact, complete enforced proof admits a new multi-user session."""
    value = state(value)
    reasons = []
    if value['mode'] != 'enforced':
        reasons.append('governance.not_enforced')
    if value['candidate_commit'] != expected_commit or value['contract_digest'] != expected_contract_digest:
        reasons.append('governance.stale_migration_proof')
    reasons.extend('governance.gate_missing.' + name for name in sorted(GATES - set(value['verified_gates'])))
    reasons.extend('governance.surface_missing.' + name for name in sorted(SURFACES - set(value['verified_surfaces'])))
    return {'allowed': not reasons, 'reasons': reasons}


def transition(previous, proposed, *, expected_commit, expected_contract_digest):
    previous, proposed = state(previous), state(proposed)
    c.require(not (previous['mode'] == 'enforced' and proposed['mode'] != 'enforced'),
              'legacy_reopening_forbidden')
    if proposed['mode'] == 'enforced':
        c.require(admission(proposed, expected_commit=expected_commit,
                            expected_contract_digest=expected_contract_digest)['allowed'],
                  'migration_proof_incomplete')
    return proposed
