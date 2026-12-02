"""Run approved browser assertions through the contained capture adapter."""

from pathlib import Path
from urllib.parse import urlsplit

from .ids import content_digest
from .git_inspection import capture as git_capture, READ_ONLY_CONFIG, READ_ONLY_ENV
from .mission import mission_digest
from .mission_contract import mission_contract
from .outcome import _criterion_obligations


KIND = 'criterion.browser_observed'


def plans(payload):
    contract = mission_contract(payload)
    return [row for row in _criterion_obligations(payload, tuple(dict.fromkeys(contract.success_criteria)))
            if row['required_proof_type'] == 'browser']


def validate(probe):
    if not isinstance(probe, dict) or set(probe) - {'kind', 'target', 'path', 'selector', 'text', 'click'}:
        return ['Browser proof requires a bounded browser probe.']
    if probe.get('kind') != 'browser':
        return ['Browser probe kind must be browser.']
    if any(not isinstance(probe.get(key), str) or not probe[key].strip()
           or len(probe[key]) > 500 for key in ('target', 'path', 'selector', 'text')):
        return ['Browser probe requires target, path, selector, and expected visible text.']
    path = urlsplit(probe['path'])
    if not probe['path'].startswith('/') or path.scheme or path.netloc:
        return ['Browser probe path must be local to the captured project.']
    if 'click' in probe and (not isinstance(probe['click'], str) or not probe['click'].strip()
                             or len(probe['click']) > 500):
        return ['Browser click must be one bounded selector.']
    return []


def preflight(payload):
    return [{'code': 'browser_probe.invalid', 'severity': 'blocking', 'message': problem}
            for row in plans(payload) for problem in validate(row['probe'])]


def blocking_findings(payload, observed):
    findings = []
    for row in plans(payload):
        if not row['required']:
            continue
        matches = [check for check in (observed or {}).get('checks', [])
                   if check.get('criterion') == row['criterion']]
        if not observed or observed.get('status') != 'recorded' or len(matches) != 1:
            detail = ' '.join(str((observed or {}).get(key) or '') for key in ('reason', 'detail')).strip()
            findings.append('criterion.browser_unavailable: ' + row['criterion']
                            + (f' ({detail})' if detail else ''))
        elif matches[0].get('passed') is not True:
            findings.append('criterion.browser_failed: ' + row['criterion'])
    return findings


def capture(service, *, mission_id, run, allocation, head, adapter=None):
    """Record actual assertions, never derive a pass from a screenshot or prose."""
    from .manifest import generate_manifest
    from .visual_capture import BrowserCaptureAdapter, load_capture_manifest
    graph = service.graph
    mission = graph.require(mission_id)
    requested = plans(mission.payload)
    if not requested:
        return None
    if preflight(mission.payload):
        raise ValueError('browser_probe.invalid')
    root = Path(allocation.worktree_path)
    def check_checkout():
        options = dict(cwd=root, operation='browser_probe.checkout', stage='browser_probe',
                       env=READ_ONLY_ENV, config=READ_ONLY_CONFIG)
        if (git_capture(['rev-parse', 'HEAD'], **options).decode().strip() != head
                or git_capture(['status', '--porcelain', '--untracked-files=all'], **options).strip()):
            raise ValueError('browser_probe.candidate_changed')
    check_checkout()
    manifest = load_capture_manifest(root)
    if manifest is None:
        raise ValueError('browser_probe.capture_not_configured')
    targets = {row['id']: row for row in manifest['targets']}
    for row in requested:
        probe = row['probe']
        target = targets.get(probe['target'])
        if target is None or target['path'] != probe['path']:
            raise ValueError('browser_probe.target_mismatch')
        target.setdefault('criterion_checks', []).append({
            'criterion': row['criterion'], 'selector': probe['selector'],
            'text': probe['text'], 'click': probe.get('click')})
    # The adapter receives checks from the immutable approved Mission. The
    # candidate's visual-capture manifest cannot supply criterion_checks.
    binding = generate_manifest(root, str(allocation.base_commit), head)
    observer = adapter or BrowserCaptureAdapter(service.state_root)
    observed = observer.capture(repository_root=root, base_commit=str(allocation.base_commit),
                                head_commit=head, manifest=manifest)
    if observed.get('containment', {}).get('applied') is not True:
        raise ValueError('browser_probe.containment_required')
    checks = [check for target in observed['captures'] for check in target.get('criterion_checks', [])]
    expected = [check for target in manifest['targets'] for check in target.get('criterion_checks', [])]
    if len(checks) != len(expected) or any(
            {key: check.get(key) for key in want} != want or type(check.get('passed')) is not bool
            for check, want in zip(checks, expected)):
        raise ValueError('browser_probe.observation_mismatch')
    with graph.lock, graph.transaction():
        check_checkout()
        current = graph.mission_rows(mission_ids=[mission_id], limit=1)
        if (not current or current[0]['run_id'] != run.id
                or current[0]['state'] not in {'VERIFYING', 'REVIEWING', 'DRAFT_READY', 'MERGED', 'ALREADY_SATISFIED'}
                or graph.require(mission_id).digest != mission.digest
                or generate_manifest(root, str(allocation.base_commit), head).digest != binding.digest):
            raise ValueError('browser_probe.candidate_changed')
        event = graph.put_node('Event', {
            'kind': KIND, 'mission_id': mission_id, 'mission_digest': mission_digest(dict(mission.payload)),
            'run_id': run.id, 'head_commit': head, 'manifest_digest': binding.digest,
            'probe_digest': content_digest(requested), 'browser': observed.get('browser'),
            'browser_version': observed.get('browser_version'),
            'containment': observed['containment'],
            'checks': checks,
            'criterion_observations': [{'criterion': check['criterion'], 'proof_type': 'browser',
                                        'passed': check['passed']} for check in checks],
        }, {'creator': 'agentos'})
        graph.put_edge(mission_id, event.id, 'produced')
        return {'event_id': event.id, 'status': 'recorded', 'head_commit': head,
                'manifest_digest': binding.digest, 'checks': checks}


def observe(service, mission_id, run, allocation, head, payload):
    """An unavailable browser stays unavailable and is disclosed to review."""
    if not plans(payload):
        return None
    for _, event in service.graph.neighbors(mission_id, edge_type='produced', direction='out'):
        recorded = event.payload
        if (event.type == 'Event' and event.provenance.get('creator') == 'agentos'
                and recorded.get('kind') == KIND and recorded.get('run_id') == run.id
                and recorded.get('head_commit') == head
                and recorded.get('containment', {}).get('applied') is True
                and recorded.get('checks') and all(check.get('passed') is True for check in recorded['checks'])
                and recorded.get('mission_digest') == mission_digest(dict(payload))
                and recorded.get('probe_digest') == content_digest(plans(payload))):
            return {'event_id': event.id, 'status': 'recorded', 'head_commit': head,
                    'manifest_digest': recorded['manifest_digest'], 'checks': recorded['checks']}
    try:
        return capture(service, mission_id=mission_id, run=run, allocation=allocation, head=head)
    except Exception as error:
        from .flight_recorder import redact
        reason = str(getattr(error, 'code', str(error) if str(error).startswith('browser_probe.')
                             else type(error).__name__))
        detail = redact(str(getattr(error, 'detail', '') or ''))[:1000]
        service._event(run.id, 'criterion.browser_unavailable', {'reason': reason, 'detail': detail})
        return {'status': 'unavailable', 'reason': reason, 'detail': detail, 'checks': []}
