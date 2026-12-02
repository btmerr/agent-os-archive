"""Mechanical scope reduction checks; these functions grant no authority.

Callers still require the current Goal, delegated planning authority, an exact
unapproved Conversation/Mission head, and the ordinary native publication fence.
The composed result must retain every outcome and proof requirement.
"""

from collections.abc import Mapping
from pathlib import PurePosixPath

from .ids import content_digest
from .mission_contract import mission_contract
from .planning_amendments import SCOPE_FIELDS, validate_request
from .errors import ServiceError

# Canonical planning recalculates these observations after a scope change.
# Permission-bearing fields, including future unknown fields, stay compared.
DERIVED_FIELDS = frozenset({'routing', 'routing_decision', 'routing_rationale', 'mission_class', 'planning_impact',
    'obligation_contract', 'planning_amendment', 'planning_readiness_repairs',
    'criteria_coverage_repair'})
LIMIT_FIELDS = frozenset({'timeout_seconds', 'max_files', 'max_diff_lines'})


def _paths(values):
    if not isinstance(values, (list, tuple)) or not values:
        return None
    result = set()
    for raw in values:
        if (not isinstance(raw, str) or not raw or raw.startswith('/')
                or any(c in raw for c in '*?[]{}\\\0')
                or any(part in {'.', '..'} for part in raw.split('/'))):
            return None
        path = PurePosixPath(raw).as_posix()
        if path == '.':
            return None
        result.add(path)
    return result


def _contained(paths, ceilings):
    return all(any(path == ceiling or path.startswith(ceiling + '/')
                   for ceiling in ceilings) for path in paths)


def _scope_snapshot(payload):
    if not isinstance(payload, Mapping):
        return None
    contract = mission_contract(dict(payload))
    source = contract.to_payload()
    if ('writable_paths' not in source or 'limits' not in source
            or _paths(source['writable_paths']) is None or not isinstance(source['limits'], Mapping)):
        return None
    # The lossless limit mapping retains optional and future fields exactly;
    # the typed path view is used only after rejecting malformed source paths.
    return contract, source['limits']


def is_scope_narrowing(prior, amendments, expected_conversation_id, *, scope_controls=None):
    """Only a strict permission reduction with all old exclusions retained.

    Scope descriptions may clarify the smaller task. They cannot relax the
    independently retained outcome, success criteria or verification commands.
    A prose-only rewrite is not permission to bypass ordinary authorization.
    """
    try:
        changes = validate_request(amendments, expected_conversation_id)
    except ServiceError:
        return False
    if not isinstance(prior, Mapping) or set(changes) != {'scope'}:
        return False
    scope = changes['scope']
    # Previously recorded explicit scope descriptions are not the model's
    # prose to rewrite. Unapproved generated descriptions may be clarified.
    if scope_controls is not None:
        if not isinstance(scope_controls, Mapping):
            return False
        for field in ('included_scope', 'excluded_scope'):
            if (field in scope_controls and field in scope
                    and content_digest(scope[field]) != content_digest(scope_controls[field])):
                return False
    snapshot = _scope_snapshot(prior)
    if snapshot is None:
        return False
    contract, old_limits = snapshot
    old_paths = _paths(contract.writable_paths)
    new_paths = _paths(scope['writable_paths']) if 'writable_paths' in scope else old_paths
    if not old_paths or not new_paths or not _contained(new_paths, old_paths):
        return False
    smaller = not _contained(old_paths, new_paths)
    for key, value in (scope['limits'] if 'limits' in scope else {}).items():
        old = old_limits.get(key)
        if type(old) is not int or old < 1 or value > old:
            return False
        smaller = smaller or value < old
    old_exclusions = prior.get('excluded_scope', ())
    new_exclusions = scope.get('excluded_scope', old_exclusions)
    if (not isinstance(old_exclusions, (list, tuple))
            or not all(isinstance(item, str) for item in old_exclusions)
            or not set(old_exclusions) <= set(new_exclusions)):
        return False
    return smaller


def _preserved(payload):
    retained = {key: value for key, value in payload.items()
                if key not in SCOPE_FIELDS | DERIVED_FIELDS}
    envelope = retained.get('authority_envelope')
    if isinstance(envelope, Mapping):
        envelope = dict(envelope)
        writable = envelope.get('writable_data')
        if isinstance(writable, Mapping):
            envelope['writable_data'] = {key: value for key, value in writable.items() if key != 'granted'}
        retained['authority_envelope'] = envelope
    return retained


def preserves_contract(prior, revised, *, scope_controls=None):
    """Check the actual canonical result before publishing a narrowed draft."""
    if not isinstance(prior, Mapping) or not isinstance(revised, Mapping):
        return False
    old_snapshot, new_snapshot = _scope_snapshot(prior), _scope_snapshot(revised)
    if old_snapshot is None or new_snapshot is None:
        return False
    old_limits, new_limits = old_snapshot[1], new_snapshot[1]
    if (set(old_limits) != set(new_limits)
            or content_digest({key: value for key, value in old_limits.items() if key not in LIMIT_FIELDS})
               != content_digest({key: value for key, value in new_limits.items() if key not in LIMIT_FIELDS})):
        return False
    scope = {key: revised[key] for key in SCOPE_FIELDS if key in revised}
    scope['limits'] = {key: value for key, value in new_limits.items() if key in LIMIT_FIELDS}
    amendments = {'scope': scope}
    if not is_scope_narrowing(prior, amendments, 'harness-checked-head', scope_controls=scope_controls):
        return False
    envelope = revised.get('authority_envelope')
    if isinstance(envelope, Mapping):
        writable = envelope.get('writable_data')
        if not isinstance(writable, Mapping) or _paths(writable.get('granted')) != _paths(new_snapshot[0].writable_paths):
            return False
    return content_digest(_preserved(prior)) == content_digest(_preserved(revised))
