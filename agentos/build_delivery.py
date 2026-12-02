"""Requested delivery endpoints and explicit, revision-bound owner actions."""

import json
import re
from pathlib import Path

from .ids import content_digest
from .errors import ServiceError


def endpoint(payload):
    declared = (payload.get('delivery') or {}).get('endpoint')
    if declared in ('pull_request', 'merged', 'live'):
        return declared
    # Legacy missions have no typed endpoint. This only strengthens disclosure;
    # it never grants authority or chooses a destination.
    text = ' '.join(str(payload.get(k) or '') for k in ('goal', 'outcome', 'included_scope'))
    return 'live' if re.search(r'\b(deploy|publish|publication|live result|private (?:game|site).*(?:URL|release))\b', text, re.I) else 'pull_request'


def project_summary(service, row, projected):
    if projected.get('state') != 'Finished' or service.graph is None:
        return
    mission = service.graph.get(row['mission_id'])
    if mission and endpoint(mission.payload) == 'live' and row.get('run_id') and not service._receipt_for(row['run_id'], 'deploy'):
        projected.update(state='Ready to review', activity_label='Ready to publish',
                         state_detail='The code is merged. Requested publication is still required.')


def source_work(graph, binding):
    if not binding.get('work_id'):
        return None
    result = {'id': binding['work_id'], 'revision_id': binding.get('revision_id'),
              'revision_digest': binding.get('revision_digest'), 'title': 'Source Work'}
    node = graph.get(binding.get('revision_id')) if graph and binding.get('revision_id') else None
    if node and node.digest == binding.get('revision_digest'):
        from .product_copy import consumer_title
        result['title'] = consumer_title(str(node.payload.get('text') or 'Source Work'), fallback='Source Work')
    return result


def destination(service, payload):
    if not getattr(service, 'state_root', None):
        return None
    path = Path(service.state_root) / 'publication-targets.json'
    if not path.exists():
        return None
    if path.is_symlink() or path.stat().st_mode & 0o077:
        raise ServiceError('delivery.configuration_invalid', 'Publication targets must be private host configuration.')
    try:
        config = json.loads(path.read_text())
        from .mission_contract import mission_contract
        target = config.get(str(Path(mission_contract(payload).repository.root).resolve()))
        if target is not None:
            from .static_publication import validate_target
            validate_target(target)
        return target
    except (ValueError, KeyError, TypeError, OSError) as exc:
        raise ServiceError('delivery.configuration_invalid', str(exc)) from exc


def view(service, detail):
    payload = detail.get('mission') or {}
    target = destination(service, payload)
    requested = endpoint(payload)
    receipt = detail.get('outcome_receipt') or {}
    claims = receipt.get('claims') or {}
    confirmed = lambda key: claims.get(key, {}).get('status') == 'confirmed'
    remaining = ([key for key in ('merged', 'deployed') if not confirmed(key)] if requested == 'live'
                 else ['merged'] if requested == 'merged' and not confirmed('merged') else [])
    state = detail.get('state')
    certificate = receipt.get('completion_certificate') or {}
    eligible = state in ('DRAFT_READY', 'MERGED') and certificate.get('complete') is True and confirmed('verified') and confirmed('independently_reviewed')
    action = ('publish' if state == 'MERGED' else 'merge') if eligible and (
        state == 'DRAFT_READY' or 'deployed' in remaining) else None
    reason = None
    if requested == 'live' and not target and 'deployed' in remaining:
        reason = 'An owner must configure a publication destination for this repository.'
        if action == 'publish':
            action = None
    return {'endpoint': requested, 'remaining': remaining, 'complete': not remaining and confirmed('pull_request'),
            'action': action, 'label': 'Publish reviewed result' if action == 'publish' else 'Merge reviewed change',
            'description': ('Publish the recorded merge to ' + target['url'] if action == 'publish'
                            else 'Merge this reviewed change once. This does not grant automatic merge permission.'),
            'reason': reason, 'url': target['url'] if target else None,
            'binding_digest': content_digest({'mission': detail.get('mission_digest'), 'run': detail.get('run_id'),
                'state': state, 'candidate': certificate.get('candidate_binding'), 'target': target})}


def perform(service, mission_id, *, actor, owner, binding_digest):
    if owner is not True:
        raise ServiceError('delivery.owner_required', 'Only an authenticated owner can approve delivery.')
    detail = service.show(mission_id)
    current = view(service, detail)
    if not binding_digest or binding_digest != current['binding_digest']:
        raise ServiceError('delivery.result_changed', 'Reload the Build and approve the current result.')
    if current['action'] == 'merge':
        return service.merge_delivered(mission_id, delegated_by=actor)
    if current['action'] == 'publish':
        from .static_publication import publish
        return publish(service, detail, destination(service, detail['mission']), actor=actor)
    if current['complete'] and current['endpoint'] == 'live':
        receipt = service._receipt_for(detail['run_id'], 'deploy')
        if receipt:
            return {'published': True, 'receipt_id': receipt.id, 'already_recorded': True}
    raise ServiceError('delivery.unavailable', current['reason'] or 'No delivery action is available.')


def post(request, service, parsed, match):
    from .server import _post_ctx, _owner_actor
    ctx = _post_ctx(request)
    agent = parsed.path.startswith('/api/agent/')
    owner = getattr(getattr(ctx, 'principal', None), 'owner', False) if agent else getattr(request, '_native_browser_owner', False)
    result = perform(service, match.group(1), actor=ctx.actor if agent else _owner_actor(request),
                     owner=owner, binding_digest=ctx.body.get('binding_digest'))
    if agent:
        ctx.result = result
    else:
        request._send_json(result)
