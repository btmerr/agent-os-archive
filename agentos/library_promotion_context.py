"""Observed repository and automation context for an owner confirmation."""
from pathlib import Path

from . import brain_delegation as delegation, brain_trust, policy
from .ids import content_digest
from .library_materials import MaterialError


def repositories(service, graph, canonical):
    if not hasattr(graph,'database'):
        roots = [str(service.state_root)]
    else:
        from .storage.query_documents import read_scope
        with read_scope(graph) as conn:
            rows = conn.execute('SELECT root FROM checkouts WHERE workspace_id=%s AND '
                'project_id=%s AND host_id=%s ORDER BY root LIMIT 33',
                (graph.scope.workspace,graph.project,service.registry.host)).fetchall()
        if len(rows)>32:
            raise MaterialError('library.repository_ambiguous',409)
        registered = {row['root'] for row in rows}
        roots = sorted({canonical(root) for root in registered} & registered)
    return [dict(id=content_digest([str(getattr(graph,'project','local')),root]),root=root,
                 label=Path(root).name or root) for root in roots]


def automation(graph, identity, root, creator, text):
    from .brain import BRAIN_EPOCH
    enabled = policy.get_bool('brain.enabled')
    mode = policy.get_enum('brain.mode')
    low_risk = policy.get_bool('autonomy.low_risk_spec_auto_approval')
    trust = brain_trust.trust_snapshot(graph,identity,brain_trust.CLASS_PLAN_QUEUED,
        required_ratifications=policy.get_int('brain.trust.required_ratifications'))
    protected = brain_trust.named_enforcement_paths({'text':text})
    grants = []
    for decision in delegation._grant_decisions(graph,actor=brain_trust.OPERATOR_ACTOR,repository_identity=identity):
        if decision.payload.get('scope_kind') not in delegation.REPOSITORY_SCOPES or decision.payload.get('repo_root')!=root:
            continue
        answer = delegation._owner_answer(graph,decision,actor=brain_trust.OPERATOR_ACTOR)
        if not answer or not delegation.same_person(delegation._answer_owner(answer),creator):
            continue
        active_classes = []
        for action in (brain_trust.CLASS_PLAN_QUEUED,brain_trust.CLASS_MISSION_APPROVAL):
            try:
                delegation._require_grant(graph,delegation._grant_head(decision,answer,identity),
                    action_class=action,repository_identity=identity,brain_epoch=BRAIN_EPOCH,
                    actor=brain_trust.OPERATOR_ACTOR)
                active_classes.append(action)
            except delegation.DelegationError:
                continue
        if active_classes:
            grants.append(dict(id=decision.id,digest=decision.digest,answer_id=answer.id,
                               answer_digest=answer.digest,classes=active_classes))
    plan_grant = any(brain_trust.CLASS_PLAN_QUEUED in g['classes'] for g in grants)
    execute_grant = any(brain_trust.CLASS_MISSION_APPROVAL in g['classes'] for g in grants)
    auto_plan = not protected and (trust['graduated'] or plan_grant)
    planning = ('The Operator Brain is disabled. This action only adds the queued Idea.' if not enabled else
                'This draft names protected paths. The operator must recheck its eligibility before planning.' if protected else
                'The Operator Brain may plan this Idea automatically when it processes this repository.' if auto_plan else
                'Operator Brain planning currently asks for authorization for a new Idea from you.')
    execution = ('Eligible low-risk missions may be approved automatically under the current policy.' if low_risk else
                 'A current repository grant may approve qualifying missions automatically.' if execute_grant else
                 'Execution needs a mission approval; this action does not supply one.')
    return dict(brain_enabled=enabled,brain_mode=mode,planning_automatic=auto_plan,
        low_risk_auto_approval=low_risk,repository_grants=grants,planning=planning,execution=execution,
        note='Existing eligibility and approval checks still apply. No new execution permission is granted.')
