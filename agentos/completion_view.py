"""Consumer explanations of the canonical certificate, without lifecycle changes."""

from collections.abc import Mapping

from .mission_contract import mission_contract


def gaps(receipt):
    certificate = receipt.get('completion_certificate') or {}
    rows = []
    for index, row in enumerate(certificate.get('criteria') or [], 1):
        if not row.get('required', True) or row.get('classification') in {
                'verified', 'review-supported', 'owner-observed'}:
            continue
        proof = row.get('required_proof_type', 'review')
        name = {'review': 'independent review', 'command': 'test or command evidence',
                'browser': 'browser evidence', 'device': 'device evidence',
                'owner': 'owner confirmation', 'live': 'live deployment evidence'}.get(proof, proof)
        state = row.get('classification', 'unobserved')
        reason = 'failed' if state == 'violated' else 'is stale' if state == 'invalidated' else 'is not recorded'
        rows.append({'criterion': row['criterion'], 'number': index, 'proof_type': proof,
                     'classification': state, 'message': f'Criterion {index}: {name} {reason}.'})
    return rows


def summary(receipt):
    if not isinstance(receipt, Mapping):
        return None
    certificate = receipt.get('completion_certificate') or {}
    if not certificate.get('applicable'):
        return None
    missing = gaps(receipt)
    complete = certificate.get('complete') is True
    delivery = receipt.get('requested_delivery') or {}
    if delivery.get('remaining') and delivery.get('endpoint') != 'pull_request':
        return {'complete': False, 'summary': 'Candidate proof is separate from requested delivery. Still needed: '
                + ', '.join(delivery['remaining']) + '.', 'gaps': missing}
    label = 'Required criterion evidence is complete.' if complete else 'Required evidence is incomplete.'
    if not complete and missing:
        label = f"Required evidence is incomplete for {len(missing)} " + (
            'criterion.' if len(missing) == 1 else 'criteria.')
    if certificate.get('blocking_review_refs'):
        label = 'Independent review rejected this result.'
    overall = receipt.get('overall')
    prefix = ('The change was merged. ' if overall == 'merged' else
              'Recorded as already satisfied without a new change. ' if overall == 'already_satisfied' else '')
    return {'complete': complete, 'summary': prefix + label, 'gaps': missing}


def followup(mission, receipt):
    certificate = receipt.get('completion_certificate') or {}
    if certificate.get('mission_state') not in {'MERGED', 'ALREADY_SATISFIED'}:
        return None
    view = summary(receipt)
    contract = mission_contract(mission.payload)
    root = contract.repository.root
    deployment_missing = (receipt.get('overall') == 'merged'
        and (receipt.get('claims', {}).get('deployed') or {}).get('status') == 'not_recorded')
    if not view or (view['complete'] and not deployment_missing) or not root:
        return None
    binding = certificate.get('candidate_binding') or {}
    lines = [f"Verify outstanding requirements from Build {mission.id}.",
             f"Original request: {contract.goal}",
             f"Recorded candidate: {binding.get('candidate_head') or 'not recorded'}.",
             '', 'Required checks:']
    lines.extend(f"- {row['criterion']} (required proof: {row['proof_type']}; "
                 f"recorded state: {row['classification']})" for row in view['gaps'])
    if certificate.get('blocking_review_refs'):
        lines.append('- Resolve the recorded independent-review rejection and obtain fresh review.')
    if deployment_missing:
        lines.append('- Deployment evidence is not recorded. Check the actual active build and its relationship to the merge before recording current deployment evidence; do not invent a historical receipt.')
    lines += ['', 'Plan a new verification Build against current code. Preserve the original Build and its evidence.',
              'State what was actually observed and bind new proof to the checked revision. A current pass does not prove the historical candidate.',
              'Keep browser/device observations distinct from automated checks and independent review.',
              'This Work note does not authorize execution, merge, deployment, or changing the original acceptance criteria.']
    return {'label': 'Create verification follow-up', 'repo_root': str(root), 'text': '\n'.join(lines),
            'description': ('Deployment evidence is not recorded. ' if deployment_missing else '')
                + 'Creates a Work note for planning and approval. The original evidence stays unchanged.'}
