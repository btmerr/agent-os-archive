"""Read-only maintenance ancestry from supersession or an audited reply Job.

A delivered predecessor need not be cancelled to prove where its corrective
proposal came from. A queued Job, model text, or a Conversation tag alone is
not a lineage edge. Current grants still enforce the original path, resource
and runtime bounds after this ancestry has been established.
"""

from contextvars import ContextVar

from .storage.node_reads import select
from .storage.query_documents import read_scope

_WALK = ContextVar('maintenance_lineage_walk', default=None)


def _conversation_streams(graph, parent, starts):
    proposers = [(edge, node) for edge, node in graph.neighbors(
        parent.id, edge_type='proposes', direction='in') if node.type == 'Conversation']
    if len(proposers) != 1:
        return None
    edge, proposer = proposers[0]
    streams, roots = {f'edge:{edge.id}'}, set()
    for identity in (*starts, proposer.id):
        seen = set()
        while isinstance(identity, str) and identity and identity not in seen and len(seen) < 100:
            node = graph.get(identity)
            if node is None or node.type != 'Conversation':
                return None
            seen.add(identity)
            streams.add(f'node:{identity}')
            older = [(link, other) for link, other in graph.neighbors(
                identity, edge_type='supersedes') if other.type == 'Conversation']
            if not older:
                roots.add(identity)
                break
            if len(older) != 1:
                return None
            link, other = older[0]
            streams.add(f'edge:{link.id}')
            identity = other.id
        else:
            return None
    return streams if len(roots) == 1 else None


def _admitted_before_publication(graph, job_id, mission, parent, event, binding):
    values = [parent.id, mission.id, event.id, *(binding.get(key) for key in
        ('goal_id', 'decision_id', 'answer_id', 'conversation_id'))]
    if any(not isinstance(identity, str) or not identity for identity in values):
        return False
    identities = set(values)
    links = [edge for identity, kind, target in (
        (binding['decision_id'], 'decides', binding['goal_id']),
        (binding['answer_id'], 'answers', binding['decision_id']))
        for edge, node in graph.neighbors(identity, edge_type=kind) if node.id == target]
    if len(links) != 2:
        return False
    from .storage.job_views import JobViews
    job = JobViews(graph, graph.blobs).read(job_id)
    request = job.get('request') if isinstance(job, dict) else None
    if not isinstance(request, dict):
        return False
    conversations = _conversation_streams(graph, parent,
        (binding['conversation_id'], request.get('conversation_id')))
    if conversations is None:
        return False
    streams = {f'node:{identity}' for identity in identities} | {f'edge:{edge.id}' for edge in links} | {f'job:{job_id}'}
    streams.update(conversations)
    with read_scope(graph) as conn:
        rows = conn.execute('SELECT stream,position,principal_id,kind FROM journal '
            'WHERE workspace_id=%s AND project_id=%s AND version=0 AND stream=ANY(%s)',
            (graph.scope.workspace, graph.project, list(streams))).fetchall()
    records = {row['stream']: row for row in rows}
    if records.keys() != streams:
        return False
    admission = records[f'job:{job_id}']
    later = {f'node:{mission.id}', f'node:{event.id}'}
    earlier = streams - later - {f'job:{job_id}'}
    return (admission['kind'] == 'job.accepted'
        and all(records[key]['position'] < admission['position'] for key in earlier)
        and all(records[key]['position'] > admission['position']
                and records[key]['principal_id'] == admission['principal_id'] for key in later))


def _reply_source(graph, mission):
    from . import brain_maintenance as maintenance, brain_trust
    job_id = mission.provenance.get('planning_job')
    if mission.provenance.get('creator') != 'oracle' or not isinstance(job_id, str) or not job_id:
        return None
    events = select(graph, 'Event', payload={'kind': 'operator_brain.action',
        'action': 'reply', 'status': 'success', 'result.job_id': job_id},
        provenance={'creator': brain_trust.OPERATOR_ACTOR}, limit=2)
    if len(events) != 1:
        return None
    event = events[0]
    binding = event.payload.get('goal_delegation')
    if not maintenance.is_binding(binding):
        return None
    parent = graph.get(str(binding.get('mission_id') or ''))
    if parent is None or parent.type != 'Mission' or parent.id == mission.id:
        return None
    if maintenance._published_reply_mission_id(graph, event) != mission.id:
        return None
    if not _admitted_before_publication(graph, job_id, mission, parent, event, binding):
        return None
    return parent, event


def ancestors(graph, mission):
    from . import brain_maintenance as maintenance
    context = _WALK.get()
    token = None
    if context is None:
        context = {'active': set(), 'done': {}}
        token = _WALK.set(context)
    key = (id(graph), mission.id)
    try:
        if key in context['done']:
            return set(context['done'][key])
        if key in context['active'] or len(context['active']) >= 100:
            maintenance._refuse('lineage_unavailable')
        context['active'].add(key)
        try:
            seen, pending = set(), [mission]
            while pending:
                node = pending.pop()
                if node.id in seen:
                    continue
                if len(seen) >= 100:
                    maintenance._refuse('lineage_unavailable')
                seen.add(node.id)
                parents = [parent for _, parent in graph.neighbors(node.id, edge_type='supersedes')
                           if parent.type == 'Mission']
                if not parents and (source := _reply_source(graph, node)) is not None:
                    parent, event = source
                    # Complete the older source first. Its audit then uses the
                    # cached completed ancestry, never an unverified edge.
                    parent_family = ancestors(graph, parent)
                    if maintenance.audit(graph, event):
                        seen.update(parent_family)
                pending.extend(parents)
                if len(seen) > 100:
                    maintenance._refuse('lineage_unavailable')
            context['done'][key] = frozenset(seen)
            return seen
        finally:
            context['active'].discard(key)
    finally:
        if token is not None:
            _WALK.reset(token)
