"""Saved collections and searchable operator decisions, scoped to source access."""
from uuid import UUID

from .ids import content_digest, utc_now
from .library_materials import MaterialError
from .library_source_registry import owner
from .storage.node_reads import iter_select

KIND = 'library.collection'


def collections(catalog):
    seen, result = set(), []
    visible=catalog.archive.latest()
    for node in iter_select(catalog.archive.graph, 'Evidence', payload={'kind': KIND}, insertion_order=True):
        p = node.payload
        if p['collection_id'] in seen: continue
        seen.add(p['collection_id'])
        if p['archived']: continue
        members = [m for m in p['members'] if m['id'] in visible and catalog.archive.allowed(m)]
        result.append(dict(id=p['collection_id'], revision=node.id, name=p['name'], members=members))
    return sorted(result, key=lambda c: (c['name'].casefold(), c['id']))


def save_collection(service, catalog, body):
    required = {'request_id', 'id', 'base_revision', 'name', 'members', 'archived'}
    if (not isinstance(body, dict) or set(body) != required or not isinstance(body['name'], str)
            or not 1 <= len(body['name'].strip()) <= 100 or type(body['archived']) is not bool
            or not isinstance(body['members'], list) or len(body['members']) > 5000):
        raise MaterialError('library.collection_invalid')
    try:
        ident, request_id = str(UUID(body['id'])), str(UUID(body['request_id']))
    except (ValueError, TypeError, AttributeError) as exc:
        raise MaterialError('library.collection_invalid') from exc
    graph = service.graph
    with graph.lock, graph.transaction():
        actor = owner(graph); digest = content_digest(body)
        prior = next(iter_select(graph, 'Evidence', payload=dict(kind=KIND, request_id=request_id, actor=actor)), None)
        if prior:
            if prior.payload['request_digest'] != digest: raise MaterialError('library.request_conflict', 409)
            return dict(id=ident, revision=prior.id)
        current = next(iter_select(graph, 'Evidence', payload=dict(kind=KIND, collection_id=ident), insertion_order=True), None)
        if body['base_revision'] != (current.id if current else None):
            raise MaterialError('library.collection_changed', 409)
        docs, _ = catalog.scan(); visible = {(d['id'], d['source_key']): d for d in docs}
        members, seen = [], set()
        for item in body['members']:
            if not isinstance(item, dict) or set(item) != {'id', 'source_id', 'source_key'}:
                raise MaterialError('library.collection_invalid')
            if any(not isinstance(v, str) for v in item.values()): raise MaterialError('library.collection_invalid')
            doc = visible.get((item['id'], item['source_key']))
            if not doc or doc['source_id'] != item['source_id']:
                raise MaterialError('library.source_unavailable', 409)
            if item['id'] not in seen: members.append(item); seen.add(item['id'])
        catalog.archive.capture([visible[(m['id'],m['source_key'])] for m in members],actor=actor,owner=True)
        members=[{**m,'id':catalog.archive.canonical(m['id'],m['source_key'],m['source_id'])} for m in members]
        node = graph.put_node('Evidence', dict(kind=KIND, collection_id=ident, name=body['name'].strip(),
            archived=body['archived'], members=members, actor=actor, saved_at=utc_now(),
            request_id=request_id, request_digest=digest), {'creator': actor})
        if current: graph.put_edge(node.id, current.id, 'supersedes')
        return dict(id=ident, revision=node.id)


def organize(catalog, docs):
    """Index the latest saved assessment and draft per scope; never leak removed grants."""
    graph = catalog.archive.graph
    by_id = {d['id']: {**d, 'saved_text': '', 'prepared': False, 'linked': False, 'promoted': False} for d in docs}
    seen = set()
    for kind in ('library.review', 'library.idea_draft', 'library.existing_idea_link', 'library.promotion'):
        for node in iter_select(graph, 'Evidence', payload={'kind': kind}, insertion_order=True):
            p = node.payload; doc = by_id.get(p.get('material_id'))
            if doc is None or p.get('source_key') != doc['source_key']: continue
            key = kind, doc['id'], p.get('scope_id', 'document')
            if key in seen: continue
            seen.add(key)
            if kind == 'library.review':
                doc['saved_text'] += '\n' + p['note']; doc['linked'] |= bool(p.get('links'))
            elif kind == 'library.idea_draft':
                doc['saved_text'] += '\n' + '\n'.join(p['fields'].values()); doc['prepared'] = True
                doc['linked'] |= bool(p.get('related_work'))
            elif kind == 'library.promotion': doc['promoted'] = True; doc['linked'] = True
            else: doc['linked'] = True
    return list(by_id.values())
