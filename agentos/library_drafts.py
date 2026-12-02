"""Durable Library preparation; never creates an Idea or execution authority."""
from uuid import UUID

from .ids import content_digest, utc_now
from .library_materials import MaterialError
from .library_reviews import KIND as REVIEW_KIND, ReviewStore
from .storage.node_reads import iter_select

KIND = 'library.idea_draft'
FIELDS = {'title': 300, 'outcome': 10000, 'success_criteria': 10000,
          'included_scope': 10000, 'excluded_scope': 10000,
          'constraints': 10000, 'dependencies': 10000}


def destinations(graph):
    from .storage.query_documents import read_scope
    with read_scope(graph) as conn:
        rows = conn.execute('SELECT p.id,p.name FROM projects p JOIN memberships m '
            'ON m.workspace_id=p.workspace_id AND m.project_id=p.id '
            'WHERE p.workspace_id=%s AND m.principal_id=%s AND m.role=%s ORDER BY p.name,p.id',
            (graph.scope.workspace, graph.scope.principal, 'owner')).fetchall()
    return [dict(id=str(row['id']), name=row['name']) for row in rows]


class DraftStore:
    def __init__(self, graph, blobs=None, *, service=None, canonical=None):
        self.graph = graph
        self.blobs, self.service, self.canonical = blobs, service, canonical

    def latest(self, document, scope):
        return next(iter_select(self.graph, 'Evidence', payload=dict(kind=KIND,
            material_id=document['id'], source_key=document['source_key'], scope_id=scope),
            insertion_order=True), None)

    def revision(self, document, scope, revision=None):
        if revision is None:
            return self.latest(document,scope)
        node=self.graph.get(revision)
        if (node is None or node.type!='Evidence' or any(node.payload.get(k)!=v for k,v in
                dict(kind=KIND,material_id=document['id'],source_key=document['source_key'],scope_id=scope).items())):
            raise MaterialError('library.draft_unavailable',404)
        return node

    def view(self, node, document):
        from .library_comparison import selected_views
        p = node.payload
        if p['source_key'] != document['source_key']:
            raise MaterialError('library.draft_unavailable', 404)
        current = ReviewStore(self.graph).latest(document['id'], p['scope_id'], document['source_key'])
        proposal=p.get('agent_proposal')
        result = dict(id=node.id, agent_proposal=proposal, unknowns=(proposal or {}).get('unknowns',[]),
            revisions=self.revisions(p), related_work=selected_views(self.graph,p.get('related_work',[])), **{k:p[k] for k in ('draft_id', 'review_id', 'scope_id',
            'scope_title', 'source_digest', 'source_snapshot', 'source_title', 'review_note',
            'reviewer', 'reviewed_at', 'links', 'project_id', 'project_name', 'fields',
            'saved_by', 'saved_at', 'request_id')},
            source_changed=p['source_digest'] != document['digest'] or any(r['status']!='current' for r in document.get('candidate_freshness',[])),
            review_changed=current is None or current.id != p['review_id'])
        if proposal:
            from .library_evidence_freshness import saved_status
            result['evidence_freshness']=saved_status(self.graph,proposal,service=self.service,canonical=self.canonical)
        return result

    def revisions(self, payload):
        records=iter_select(self.graph,'Evidence',payload=dict(kind=KIND,**{key:payload[key]
            for key in ('material_id','source_key','scope_id','draft_id')}),insertion_order=True,newest_first=False)
        return [dict(id=node.id,**{key:node.payload[key] for key in ('saved_at','saved_by')},
            job_id=(node.payload.get('agent_proposal') or {}).get('job_id')) for node in records]

    def proposal(self, document, body, fields):
        from .library_agent_review_jobs import proposal_for_save
        proposal=proposal_for_save(self.graph,document,{**body,'source_digest':document['digest']},self.blobs,
            service=self.service,canonical=self.canonical,include_draft=True)
        if proposal:
            proposal['corrected_fields']=[name for name in FIELDS if fields[name]!=proposal['proposed_fields'][name]]
        return proposal

    def save(self, document, body, *, actor, owner, refresh_document=None):
        if owner is not True or not actor:
            raise MaterialError('library.draft_owner_required', 403)
        required = {'request_id', 'source_key', 'scope_id', 'review_id', 'base_draft_id',
                    'project_id', 'fields'}
        if not isinstance(body, dict) or set(body)-{'related_work','rebind_review','proposal_job_id','proposal_reconciled'} != required:
            raise MaterialError('library.draft_fields_invalid')
        try:
            UUID(body['request_id'])
        except (ValueError, TypeError, AttributeError) as exc:
            raise MaterialError('library.request_id_invalid') from exc
        fields = body['fields']
        if 'rebind_review' in body and type(body['rebind_review']) is not bool:
            raise MaterialError('library.draft_invalid')
        if (not isinstance(fields, dict) or set(fields) != set(FIELDS)
                or any(not isinstance(fields[k], str) or len(fields[k]) > limit for k,limit in FIELDS.items())
                or any(not isinstance(body[k], str) or len(body[k]) > 200
                       for k in ('scope_id', 'review_id', 'project_id', 'source_key'))
                or (body['base_draft_id'] is not None and not isinstance(body['base_draft_id'], str))):
            raise MaterialError('library.draft_invalid')
        graph = self.graph
        digest = content_digest(dict(material=document['id'], body=body, actor=actor))
        with graph.lock, graph.transaction() as tx:
            role = tx.conn.execute('SELECT role FROM memberships WHERE workspace_id=%s AND '
                'project_id=%s AND principal_id=%s',
                (tx.scope.workspace, tx.project, tx.scope.principal)).fetchone()
            if not role or role['role'] != 'owner' or actor != str(tx.scope.principal):
                raise MaterialError('library.draft_owner_required', 403)
            if refresh_document:
                document = refresh_document()
            if body['source_key'] != document['source_key']:
                raise MaterialError('library.source_changed', 409)
            project = next((p for p in destinations(graph) if p['id'] == body['project_id']), None)
            if project is None:
                raise MaterialError('library.draft_destination_unavailable', 403)
            repeated = next(iter_select(graph, 'Evidence', payload=dict(kind=KIND,
                request_id=body['request_id'], saved_by=actor)), None)
            if repeated:
                if repeated.payload['request_digest'] != digest:
                    raise MaterialError('library.request_conflict', 409)
                return dict(draft=self.view(repeated, document), already_saved=True, current_source_digest=document['digest'])
            previous = self.latest(document, body['scope_id'])
            if body['base_draft_id'] != (previous.id if previous else None):
                raise MaterialError('library.draft_changed', 409)
            review = graph.get(body['review_id'])
            if (review is None or review.type != 'Evidence' or review.payload.get('kind') != REVIEW_KIND
                    or any(review.payload.get(k) != v for k,v in dict(material_id=document['id'],
                        source_key=document['source_key'], scope_id=body['scope_id']).items())
                    or review.payload['disposition'] != 'worth_pursuing'):
                raise MaterialError('library.draft_review_required', 409)
            if previous and not body.get('rebind_review'):
                if body['review_id'] != previous.payload['review_id']:
                    raise MaterialError('library.draft_binding_changed', 409)
            else:
                current = ReviewStore(graph).latest(document['id'], body['scope_id'], document['source_key'])
                if current is None or review.id != current.id or review.payload['source_digest'] != document['digest']:
                    raise MaterialError('library.draft_review_stale', 409)
            p = review.payload
            from .library_comparison import selected_records
            related = selected_records(graph,project['id'],body.get('related_work',
                previous.payload.get('related_work',[]) if previous else []))
            proposal=self.proposal(document,body,fields)
            node = graph.put_node('Evidence', dict(kind=KIND, schema='agentos.library-idea-draft.v1',
                related_work=related, agent_proposal=proposal,
                material_id=document['id'], source_key=document['source_key'], scope_id=p['scope_id'],
                scope_title=p['scope_title'], source_title=p['source_title'], source_digest=p['source_digest'],
                source_snapshot=p['source_snapshot'], review_id=review.id, review_note=p['note'],
                reviewer=p['reviewer'], reviewed_at=p['saved_at'], links=p['links'],
                draft_id=previous.payload['draft_id'] if previous else body['request_id'],
                project_id=project['id'], project_name=project['name'], fields=fields,
                saved_by=actor, saved_at=utc_now(), request_id=body['request_id'], request_digest=digest),
                {'creator': actor})
            if previous:
                graph.put_edge(node.id, previous.id, 'supersedes')
            graph.put_edge(node.id, review.id, 'derived_from')
            return dict(draft=self.view(node, document), already_saved=False, current_source_digest=document['digest'])
