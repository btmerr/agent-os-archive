"""Owner-confirmed, atomic promotion of one Library candidate into an Idea."""
from uuid import UUID

from .ids import content_digest, utc_now
from .idea_queue import IdeaQueue
from .library_comparison import LINK_KIND, project_graph, selected_records, selected_views
from .library_drafts import DraftStore, destinations
from .library_materials import MaterialError
from .library_reviews import ReviewStore
from .storage.node_reads import iter_select

KIND = 'library.promotion'
REQUEST_KIND = 'library.promotion_request'
LABELS = {'outcome':'Outcome','success_criteria':'Success criteria','included_scope':'Included scope',
          'excluded_scope':'Excluded scope','constraints':'Constraints','dependencies':'Dependencies'}


def idea_text(fields, refs=()):
    text = fields['title'].strip()+'\n\n'+'\n\n'.join(
        '## '+label+'\n'+fields[key].strip() for key,label in LABELS.items() if fields[key].strip())
    if refs:
        text += '\n\n## Related work (context, not proof of completion)\n'+'\n'.join(
            '- '+ref['relation'].replace('_',' ')+': '+ref['id'] for ref in refs)
    return text


def work_document(fields, refs):
    sections=[dict(heading=label,body=fields[key]) for key,label in LABELS.items() if key!='dependencies' and fields[key].strip()]
    if refs:
        sections.append(dict(heading='Related work (context, not proof of completion)',
            items=[ref['relation'].replace('_',' ')+': '+ref['id'] for ref in refs]))
    if fields['dependencies'].strip():
        sections.append(dict(heading='Dependencies',body=fields['dependencies']))
    return dict(schema_version=1,number=1,title=fields['title'].strip(),
        note=dict(sections=sections,draft_question=''),canvas=dict(view='note',items=[]),
        constraints=[],accepted_suggestions=[],references=[])


class PromotionStore:
    def __init__(self, service, canonical=lambda root:root):
        self.service,self.graph,self.canonical = service,service.graph,canonical

    def existing(self, draft):
        return next(iter_select(self.graph,'Evidence',payload=dict(kind=KIND,
            draft_id=draft.payload['draft_id'],project_id=draft.payload['project_id'])),None)

    def result(self, promotion):
        p = promotion.payload
        target = project_graph(self.graph,p['project_id'],owner=False)
        idea = target.head_of(p['idea_id'])
        return dict(promotion_id=promotion.id,idea_id=idea.id,original_idea_id=p['idea_id'],
            idea_title=idea.payload.get('text','').splitlines()[0],status=idea.payload.get('status',''),
            href=f'/work#/work/idea-{idea.id}',project_id=p['project_id'],
            repository_root=p['repository']['root'],
            project_name=p.get('project_name',p['project_id']),
            draft_revision=p['draft_revision'],review_id=p['review_id'],source_digest=p['source_digest'],
            saved_at=p['saved_at'],created_by=p['created_by'])

    def preview(self, document, scope, draft_revision, checkout, *, actor, owner):
        if hasattr(self.graph,'database'):
            from .storage.query_documents import read_scope
            with read_scope(self.graph):
                return self._preview(document,scope,draft_revision,checkout,actor=actor,owner=owner)
        with self.graph.lock:
            return self._preview(document,scope,draft_revision,checkout,actor=actor,owner=owner)

    def _preview(self, document, scope, draft_revision, checkout, *, actor, owner):
        from .library_promotion_context import repositories, automation
        if owner is not True or not actor:
            raise MaterialError('library.promotion_owner_required',403)
        if any(not isinstance(value,str) or len(value)>200 for value in (scope,draft_revision,checkout)):
            raise MaterialError('library.promotion_fields_invalid')
        project_graph(self.graph,str(getattr(self.graph,'project','local')))
        if hasattr(self.graph,'scope') and actor!=str(self.graph.scope.principal):
            raise MaterialError('library.promotion_owner_required',403)
        draft = DraftStore(self.graph).latest(document,scope)
        if not draft or draft.id!=draft_revision:
            raise MaterialError('library.draft_changed',409)
        p=draft.payload
        target=project_graph(self.graph,p['project_id'])
        project_name=next(item['name'] for item in destinations(self.graph) if item['id']==p['project_id'])
        prior=self.existing(draft)
        if prior:
            return dict(existing=self.result(prior),draft_changed=p['fields']!=prior.payload['fields']
                        or draft.id!=prior.payload['draft_revision'])
        from .library_candidates import require_current
        require_current(document)
        review=ReviewStore(self.graph).latest(document['id'],scope,document['source_key'])
        if not review or review.id!=p['review_id'] or p['source_digest']!=document['digest'] or review.payload['disposition']!='worth_pursuing':
            raise MaterialError('library.promotion_review_stale',409)
        if review.payload.get('agent_proposal'):
            from .library_evidence_freshness import saved_status, require_current
            require_current(saved_status(self.graph,review.payload['agent_proposal'],service=self.service,canonical=self.canonical))
        refs=selected_records(self.graph,p['project_id'],p.get('related_work',[]))
        alternatives=[]
        for link in iter_select(self.graph,'Evidence',payload=dict(kind=LINK_KIND,draft_id=p['draft_id'])):
            old=self.graph.get(link.payload['draft_revision'])
            if (old and old.payload['fields']==p['fields'] and link.payload['review_id']==p['review_id']
                    and link.payload['target']['project_id']==p['project_id']):
                alternatives.append(dict(link_id=link.id,target=selected_views(self.graph,[link.payload['target']])[0]))
        choices=repositories(self.service,target,self.canonical)
        chosen=next((r for r in choices if r['id']==checkout),None) if checkout else choices[0] if len(choices)==1 else None
        errors=[dict(field=k,message='Complete this field before adding the Idea.')
                for k in ('title','outcome','success_criteria') if not p['fields'][k].strip()]
        if len(p['fields']['title'].strip())>160:
            errors.append(dict(field='title',message='Work titles support 160 characters. Keep the full scope in Outcome and criteria.'))
        text=idea_text(p['fields'],refs)
        if len(text)>20000:
            errors.append(dict(field='scope',message='The complete Work document exceeds 20,000 characters. Shorten repetition or explicitly split the work; the saved draft is retained.'))
        from .brain_delegation import unparseable_dependency_entries
        findings=unparseable_dependency_entries(target,text)
        if findings:
            errors.append(dict(field='dependencies',message='Dependencies must identify existing Idea/Build IDs or supported WP labels. Keep explanatory notes in Constraints.'))
        context=None
        if chosen:
            identity=(self.service._canonical_repository_identity(chosen['root'])
                      if hasattr(self.graph,'database') else 'local:'+chosen['root'])
            context=automation(target,identity,chosen['root'],actor,text)
        binding=dict(draft_revision=draft.id,review_id=review.id,source_digest=document['digest'],
            source_key=document['source_key'],project_id=p['project_id'],fields=p['fields'],related_work=refs,
            repository=chosen,automation=context,actor=actor,linked_alternatives=alternatives,project_name=project_name)
        return dict(draft={**DraftStore(self.graph).view(draft,document),'project_name':project_name},repositories=choices,
            repository=chosen,automation=context,actor=actor,errors=errors,
            ready=bool(chosen and not errors),preview_digest=content_digest(binding),linked_alternatives=alternatives)

    def _request(self, body, digest, actor, promotion):
        receipt=self.graph.put_node('Evidence',dict(kind=REQUEST_KIND,request_id=body['request_id'],
            request_digest=digest,created_by=actor,promotion_id=promotion.id,saved_at=utc_now()),{'creator':actor})
        self.graph.put_edge(receipt.id,promotion.id,'derived_from')

    def promote(self, document, body, *, actor, owner, refresh_document=None):
        expected={'request_id','source_key','scope_id','draft_revision','checkout','preview_digest'}
        if not isinstance(body,dict) or set(body)!=expected or any(not isinstance(body[k],str) or len(body[k])>200 for k in expected):
            raise MaterialError('library.promotion_fields_invalid')
        try: UUID(body['request_id'])
        except ValueError as exc: raise MaterialError('library.request_id_invalid') from exc
        if owner is not True or not actor:
            raise MaterialError('library.promotion_owner_required',403)
        digest=content_digest(dict(material=document['id'],body=body,actor=actor))
        with self.graph.lock,self.graph.transaction():
            project_graph(self.graph,str(getattr(self.graph,'project','local')))
            if hasattr(self.graph,'scope') and actor!=str(self.graph.scope.principal):
                raise MaterialError('library.promotion_owner_required',403)
            if refresh_document: document=refresh_document()
            if document['source_key']!=body['source_key']:
                raise MaterialError('library.source_changed',409)
            repeated=next(iter_select(self.graph,'Evidence',payload=dict(kind=REQUEST_KIND,
                request_id=body['request_id'],created_by=actor)),None)
            if repeated:
                if repeated.payload['request_digest']!=digest:
                    raise MaterialError('library.request_conflict',409)
                promotion=self.graph.require(repeated.payload['promotion_id'])
                return dict(result=self.result(promotion),already_added=True)
            shown=self.preview(document,body['scope_id'],body['draft_revision'],body['checkout'],actor=actor,owner=owner)
            if shown.get('existing'):
                if shown['draft_changed']:
                    raise MaterialError('library.promotion_already_exists',409)
                promotion=self.graph.require(shown['existing']['promotion_id'])
                self._request(body,digest,actor,promotion)
                return dict(result=self.result(promotion),already_added=True)
            if not shown['ready']:
                raise MaterialError('library.promotion_incomplete',409)
            if shown['preview_digest']!=body['preview_digest']:
                raise MaterialError('library.promotion_context_changed',409)
            draft=self.graph.require(body['draft_revision']);p=draft.payload
            target=project_graph(self.graph,p['project_id'])
            queued=IdeaQueue(target,mission_row=lambda _id:None).queue(idea_text(p['fields'],p.get('related_work',[])),
                shown['repository']['root'],actor,tags=['library'],import_digest=shown['preview_digest'],
                work_revision=work_document(p['fields'],p.get('related_work',[])))
            promotion=self.graph.put_node('Evidence',dict(kind=KIND,draft_id=p['draft_id'],
                draft_revision=draft.id,review_id=p['review_id'],source_key=p['source_key'],
                source_digest=p['source_digest'],material_id=document['id'],scope_id=p['scope_id'],
                project_id=p['project_id'],idea_id=queued['id'],fields=p['fields'],related_work=p.get('related_work',[]),
                project_name=shown['draft']['project_name'],
                repository=shown['repository'],automation=shown['automation'],created_by=actor,saved_at=utc_now()),{'creator':actor})
            self.graph.put_edge(promotion.id,draft.id,'derived_from')
            origin=target.put_node('Evidence',dict(kind='library.promotion_origin',
                promotion_id=promotion.id,source_project_id=str(getattr(self.graph,'project','local')),
                source_digest=p['source_digest'],review_id=p['review_id']),{'creator':actor})
            target.put_edge(queued['id'],origin.id,'derived_from')
            self._request(body,digest,actor,promotion)
            return dict(result=self.result(promotion),already_added=False)
