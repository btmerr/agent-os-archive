"""Versioned operator assessments; never backlog or execution authority."""
from __future__ import annotations

import hashlib
import re
from uuid import UUID

from .ids import content_digest, utc_now
from .library_materials import MaterialError
from .storage.node_reads import iter_select, select

KIND = 'library.review'
DISPOSITIONS = ('worth_pursuing', 'deferred', 'already_covered', 'superseded', 'not_pursuing')
RELATIONS = ('reference', 'overlap', 'same_scope')


def sections(document):
    """Heading ancestry and occurrence distinguish sections; fenced code is inert."""
    text = document['text']
    rows = [dict(id='document', title='Whole document', text=text)]
    lines = text.splitlines(keepends=True)
    headings, stack, counts, fence = [], [], {}, None
    for index, line in enumerate(lines):
        marker = re.match(r'^\s*(`{3,}|~{3,})', line)
        if marker:
            char = marker[1][0]
            fence = None if fence == char else char if fence is None else fence
            continue
        match = re.match(r'^(#{2,6})\s+(.+?)\s*#*\s*$', line) if fence is None else None
        if not match:
            continue
        level, title = len(match[1]), match[2]
        while stack and stack[-1][0] >= level:
            stack.pop()
        ancestry = '/'.join([x[1] for x in stack] + [title])
        counts[ancestry] = counts.get(ancestry, 0) + 1
        ident = hashlib.sha256(f'{ancestry}:{counts[ancestry]}'.encode()).hexdigest()[:24]
        headings.append((index, level, ident, ancestry))
        stack.append((level, title))
    ends, opened = {}, []
    for at, depth, _, _ in headings:
        while opened and opened[-1][1] >= depth:
            ends[opened.pop()[0]] = at
        opened.append((at, depth))
    for index, level, ident, title in headings:
        end = ends.get(index, len(lines))
        rows.append(dict(id=ident, title=title, text=''.join(lines[index:end]).strip()))
    return rows


def target(graph, ident):
    node = graph.get(ident) if isinstance(ident, str) else None
    if node is None or node.type not in ('Idea', 'Conversation', 'Mission'):
        raise MaterialError('library.link_unavailable', 409)
    kind, route = {'Idea': ('Idea', 'work/idea-'), 'Conversation': ('Work', 'work/conversation-'),
                   'Mission': ('Build', 'builds/')}[node.type]
    p = node.payload
    title = str(p.get('title') or p.get('goal') or p.get('text') or p.get('question') or f'{kind} {node.id}')
    status = {'queued':'Queued','planning':'Planning','retired':'Retired','owner_spec':'Proposed'}.get(p.get('status'), '') if node.type == 'Idea' else ''
    if graph.head_of(node.id).id != node.id:
        status = 'Superseded record'
    return dict(id=node.id, kind=kind, title=title.splitlines()[0][:220],
                href=f'/work#/{route}{node.id}', digest=node.digest, status=status)


def linked_work(graph, query='', kind='', before=None):
    from .library_links import search
    return search(graph, query, kind, before)


class ReviewStore:
    def __init__(self, graph, blobs=None, *, service=None, canonical=None):
        self.graph = graph
        self.blobs = blobs
        self.service,self.canonical = service,canonical

    def records(self, material_id=None, scope_id=None):
        filters = {'kind': KIND}
        if material_id is not None:
            filters['material_id'] = material_id
        if scope_id is not None:
            filters['scope_id'] = scope_id
        return iter_select(self.graph, 'Evidence', payload=filters, insertion_order=True)

    def latest(self, material_id, scope_id, source_key=None):
        return next((node for node in self.records(material_id, scope_id)
                     if source_key is None or node.payload['source_key'] == source_key), None)

    def summaries(self):
        rows, seen, evidence_cache = {}, set(), {}
        for node in self.records():
            p = node.payload
            key = p['material_id'], p['scope_id'], p['source_key']
            if key not in seen:
                summary = {k:p[k] for k in ('scope_id', 'source_key', 'source_digest', 'disposition')}
                freshness = self._state_evidence(p, evidence_cache)
                if freshness is not None:
                    summary['evidence_freshness'] = freshness
                rows.setdefault(p['material_id'], []).append(summary)
                seen.add(key)
        return rows

    def _state_evidence(self, payload, cache=None):
        if self.service is None or self.canonical is None:
            return None
        if 'evidence_freshness' in payload:
            return payload['evidence_freshness']
        proposal = payload.get('agent_proposal')
        if not proposal:
            return None
        from .library_evidence_freshness import saved_status
        key = content_digest(proposal.get('evidence_binding'))
        if cache is not None and key in cache:
            return cache[key]
        result = saved_status(self.graph,proposal,service=self.service,canonical=self.canonical)
        if cache is not None:
            cache[key] = result
        return result

    def state(self, document, records=None):
        records = records if records is not None else list(self.records(document['id']))
        latest, seen = [], set()
        for node in records:
            p = node.payload if hasattr(node, 'payload') else node
            if p['scope_id'] not in seen and p['source_key'] == document['source_key']:
                seen.add(p['scope_id'])
                latest.append(p)
        changed = any(p['source_digest'] != document['digest'] for p in latest) or any(
            r['status']!='current' for r in document.get('candidate_freshness',[]))
        evidence = [self._state_evidence(p) for p in latest]
        unavailable = any(e and e['status']=='unavailable' for e in evidence)
        evidence_changed = any(e and e['status']=='changed' for e in evidence)
        whole = next((p for p in latest if p['scope_id'] == 'document'), None)
        status = ('source_changed' if changed else 'evidence_unavailable' if unavailable else
                  'evidence_changed' if evidence_changed else whole['disposition'] if whole else
                  'partly_reviewed' if latest else 'not_reviewed')
        return dict(status=status, needs_review=changed or unavailable or evidence_changed or whole is None,
                    reviewed_scopes=len(latest))

    def view(self, node, document, *, snapshot=False):
        p = node.payload
        if p['source_key'] != document['source_key']:
            raise MaterialError('library.review_unavailable', 404)
        result = {key: p[key] for key in ('scope_id', 'scope_title', 'disposition', 'note',
                  'source_digest', 'source_title', 'reviewer', 'saved_at', 'request_id')}
        result.update(id=node.id, source_changed=p['source_digest'] != document['digest'] or any(r['status']!='current' for r in document.get('candidate_freshness',[])))
        result['source_condition']=p.get('source_condition','available')
        result['review_basis']=p.get('review_basis','text')
        if p.get('agent_proposal'):
            result['agent_proposal'] = p['agent_proposal']
            from .library_evidence_freshness import saved_status
            result['evidence_freshness'] = saved_status(self.graph,p['agent_proposal'],service=self.service,canonical=self.canonical)
        if not snapshot:
            return result
        links = []
        for saved in p['links']:
            try:
                current = target(self.graph, saved['id'])
                links.append({**current, 'relation': saved['relation'], 'unavailable': False})
            except MaterialError:
                links.append(dict(id=saved['id'], title='Linked work unavailable', kind=saved['kind'],
                                  relation=saved['relation'], unavailable=True))
        result.update(links=links, source_snapshot=p['source_snapshot'])
        return result

    def _review_basis(self, document, body):
        if document.get('reviewable') is not False:
            return 'text'
        if (body.get('original_reviewed') is not True or body.get('scope_id')!='document'
                or document.get('snapshot_only') or body.get('proposal_job_id')):
            raise MaterialError('library.source_not_reviewable',409)
        from .storage.database import StorageError
        try:
            original=document.get('original_bytes')
            if original is None and document.get('original_ref') and self.blobs is not None:
                original=self.blobs.read(document['original_ref'])
            if not isinstance(original,bytes) or hashlib.sha256(original).hexdigest()!=document['digest']:
                raise MaterialError('library.source_not_reviewable',409)
        except (StorageError,ValueError,OSError) as exc:
            raise MaterialError('library.source_not_reviewable',409) from exc
        return 'original'

    def save(self, document, body, *, actor, owner, refresh_document=None):
        if owner is not True or not actor:
            raise MaterialError('library.review_owner_required', 403)
        allowed = {'request_id', 'source_key', 'source_digest', 'scope_id', 'base_review_id', 'disposition', 'note', 'links', 'proposal_job_id', 'proposal_reconciled', 'original_reviewed'}
        if set(body) - allowed:
            raise MaterialError('library.review_fields_invalid')
        try:
            UUID(body.get('request_id', ''))
        except (ValueError, AttributeError, TypeError) as exc:
            raise MaterialError('library.request_id_invalid') from exc
        if (body.get('disposition') not in DISPOSITIONS or not isinstance(body.get('note'), str)
                or not body['note'].strip() or len(body['note']) > 10000
                or not isinstance(body.get('links'), list) or len(body['links']) > 12
                or not isinstance(body.get('scope_id'), str)
                or ('original_reviewed' in body and type(body['original_reviewed']) is not bool)
                or (body.get('base_review_id') is not None and not isinstance(body['base_review_id'], str))):
            raise MaterialError('library.review_invalid')
        request_digest = content_digest({'material': document['id'], 'source_key': document['source_key'],
                                         'body': body, 'actor': actor})
        graph = self.graph
        # Native transaction takes the workspace commit-order lock before CAS reads.
        with graph.lock, graph.transaction() as tx:
            if hasattr(graph, 'database'):
                member = tx.conn.execute('SELECT role FROM memberships WHERE workspace_id=%s '
                    'AND project_id=%s AND principal_id=%s', (tx.scope.workspace,tx.project,tx.scope.principal)).fetchone()
                if member is None or member['role'] != 'owner':
                    raise MaterialError('library.review_owner_required', 403)
            if refresh_document is not None:
                document = refresh_document()
            if body.get('source_key') != document['source_key']:
                raise MaterialError('library.source_changed', 409)
            repeated = next(iter_select(graph, 'Evidence', payload={
                'kind': KIND, 'request_id': body['request_id'], 'reviewer': actor}), None)
            if repeated:
                if repeated.payload['request_digest'] != request_digest:
                    raise MaterialError('library.request_conflict', 409)
                return dict(review=self.view(repeated, document, snapshot=True), already_saved=True)
            if body.get('source_digest') != document['digest']:
                raise MaterialError('library.source_changed', 409)
            from .library_candidates import require_current
            require_current(document)
            review_basis=self._review_basis(document,body)
            scope = next((s for s in sections(document) if s['id'] == body['scope_id']), None)
            if scope is None:
                raise MaterialError('library.scope_changed', 409)
            previous = self.latest(document['id'], scope['id'], document['source_key'])
            if body.get('base_review_id') != (previous.id if previous else None):
                raise MaterialError('library.review_changed', 409)
            from .library_agent_review_jobs import proposal_for_save
            proposal = proposal_for_save(graph,document,body,self.blobs,service=self.service,canonical=self.canonical)
            links, ids = [], set()
            for raw in body['links']:
                if (not isinstance(raw, dict) or set(raw) != {'id', 'relation'}
                        or raw.get('relation') not in RELATIONS or not isinstance(raw.get('id'), str)
                        or raw['id'] in ids):
                    raise MaterialError('library.link_invalid')
                links.append({**target(graph, raw['id']), 'relation': raw['relation']})
                ids.add(raw['id'])
            node = graph.put_node('Evidence', dict(
                kind=KIND, schema='agentos.library-review.v1', material_id=document['id'], source_key=document['source_key'],
                source_id=document['source_id'], source_path=document['path'], source_title=document['title'],
                source_digest=document['digest'], source_snapshot=scope['text'], scope_id=scope['id'],
                source_condition=document.get('original_status','available'),
                review_basis=review_basis,
                scope_title=scope['title'], disposition=body['disposition'], note=body['note'].strip(),
                links=links, reviewer=actor, saved_at=utc_now(), request_id=body['request_id'],
                request_digest=request_digest, previous_review_id=previous.id if previous else None,
                **({'agent_proposal':proposal} if proposal else {}),
            ), {'creator': actor})
            if previous:
                graph.put_edge(node.id, previous.id, 'supersedes')
            return dict(review=self.view(node, document, snapshot=True), already_saved=False)
