"""Owner-prepared Ideas from exact retained source passages."""
from uuid import UUID

from .ids import content_digest
from .library_drafts import DraftStore, FIELDS
from .library_materials import MaterialError
from .library_reviews import ReviewStore, sections
from .library_source_adapters import document_from_bytes
from .library_source_registry import owner
from .storage.node_reads import iter_select

KIND = 'library.candidate_request'


def candidate_text(title,note,refs):
    metadata='---\n'+'\n'.join('library_source_'+str(i+1)+': '+r['id']+'@'+r['digest'] for i,r in enumerate(refs))+'\n---\n'
    return metadata+'# '+title+'\n\n'+note+'\n\n'+ '\n\n'.join(
        '## Source '+str(i+1)+': '+r['title']+' · '+r['scope_title']+'\n\n'
        +r['excerpt'] for i,r in enumerate(refs))


def source_refs(catalog, raw):
    if not isinstance(raw, list) or not 1 <= len(raw) <= 12:
        raise MaterialError('library.candidate_sources_invalid')
    refs, originals = [], []
    docs, _ = catalog.scan()
    by_id={d['id']:d for d in docs}
    for item in raw:
        if (not isinstance(item, dict) or set(item)-{'original_reviewed'} != {'id','digest','scope_id','excerpt'}
                or any(not isinstance(item[k], str) for k in ('id','digest','scope_id','excerpt'))
                or ('original_reviewed' in item and type(item['original_reviewed']) is not bool)):
            raise MaterialError('library.candidate_sources_invalid')
        doc=by_id.get(item['id'])
        if doc is None:raise MaterialError('library.source_unavailable',409)
        if doc.get('original_status')=='not_checked':doc=catalog.observe(doc)
        if doc['digest'] != item['digest']:
            raise MaterialError('library.source_changed', 409)
        if doc.get('candidate_sources'):
            raise MaterialError('library.candidate_text_required', 409)
        manual=doc.get('reviewable') is False
        if manual and (item.get('original_reviewed') is not True or item['scope_id']!='document' or item['excerpt']):
            raise MaterialError('library.candidate_original_review_required',409)
        section = next((s for s in sections(doc) if s['id'] == item['scope_id']), None)
        if not section or (item['excerpt'] and item['excerpt'] not in section['text']):
            raise MaterialError('library.candidate_excerpt_changed', 409)
        text = ('Original inspected by the owner. Complete text extraction is unavailable.' if manual else item['excerpt'] or section['text'])
        refs.append(dict(id=doc['id'], digest=doc['digest'], source_id=doc['source_id'],
            source_key=doc['source_key'], title=doc['title'], scope_id=section['id'],
            scope_title=section['title'], excerpt=text, selection='original' if manual else 'excerpt' if item['excerpt'] else 'section'))
        originals.append(doc)
    if sum(len(r['excerpt'].encode()) for r in refs) > 200000:
        raise MaterialError('library.candidate_too_large', 409)
    return refs, originals


def prepare(service, catalog, body):
    required = {'request_id','title','note','sources'}
    if (not isinstance(body,dict) or set(body) != required or not isinstance(body['title'],str)
            or not 1 <= len(body['title'].strip()) <= 160 or not isinstance(body['note'],str)
            or not 1 <= len(body['note'].strip()) <= 10000):
        raise MaterialError('library.candidate_invalid')
    try: ident = str(UUID(body['request_id']))
    except (ValueError,TypeError,AttributeError) as exc: raise MaterialError('library.request_id_invalid') from exc
    graph = service.graph
    with graph.lock, graph.transaction():
        actor = owner(graph); digest = content_digest(body)
        prior = next(iter_select(graph,'Evidence',payload=dict(kind=KIND,request_id=ident,actor=actor)),None)
        if prior:
            if prior.payload['request_digest'] != digest: raise MaterialError('library.request_conflict',409)
            catalog.get(prior.payload['result']['id'],prior.payload['result']['digest'])
            return prior.payload['result']
        refs, originals = source_refs(catalog, body['sources'])
        catalog.archive.capture(originals,actor=actor,owner=True)
        for ref,original in zip(refs,originals):
            ref['id']=catalog.archive.canonical(original['id'],original['source_key'],original['source_id'])
        source = next(s for s in catalog.sources if s['id'] == 'private-imports')
        text = candidate_text(body['title'].strip(),body['note'].strip(),refs)
        doc = document_from_bytes(source,'ideas/'+ident+'.md',text.encode())
        doc.update(candidate_sources=refs,candidate_note=body['note'].strip(), category='Plan', original_status='retained')
        catalog.archive.capture([doc],actor=actor,owner=True)
        doc['candidate_freshness']=[dict(id=r['id'],status='current') for r in refs]
        review = ReviewStore(graph).save(doc,dict(request_id=str(UUID(ident)),source_key=doc['source_key'],
            source_digest=doc['digest'],scope_id='document',base_review_id=None,disposition='worth_pursuing',
            note=body['note'].strip(),links=[]),actor=actor,owner=True)['review']
        fields = {key:'' for key in FIELDS};fields.update(title=body['title'].strip(),outcome=body['note'].strip())
        DraftStore(graph).save(doc,dict(request_id=ident,source_key=doc['source_key'],scope_id='document',
            review_id=review['id'],base_draft_id=None,project_id=str(graph.project),fields=fields),actor=actor,owner=True)
        result = dict(id=doc['id'],digest=doc['digest'])
        graph.put_node('Evidence',dict(kind=KIND,request_id=ident,actor=actor,request_digest=digest,result=result),{'creator':actor})
        return result


def recheck(service,catalog,body):
    if (not isinstance(body,dict) or set(body)!={'id','digest','request_id'}
            or any(not isinstance(v,str) for v in body.values())):
        raise MaterialError('library.candidate_invalid')
    try:request_id=str(UUID(body['request_id']))
    except ValueError as exc:raise MaterialError('library.request_id_invalid') from exc
    graph=service.graph
    with graph.lock,graph.transaction():
        actor=owner(graph);digest=content_digest(body)
        prior=next(iter_select(graph,'Evidence',payload=dict(kind=KIND,request_id=request_id,actor=actor)),None)
        if prior:
            if prior.payload['request_digest']!=digest:raise MaterialError('library.request_conflict',409)
            catalog.get(prior.payload['result']['id'],prior.payload['result']['digest'])
            return prior.payload['result']
        doc=catalog.get(body['id'],body['digest']);current=catalog.refresh(doc)
        if current['digest']!=body['digest']:raise MaterialError('library.source_changed',409)
        if not doc.get('candidate_sources'):raise MaterialError('library.candidate_invalid')
        docs,_=catalog.scan();by_id={d['id']:d for d in docs};raw=[]
        for ref in doc['candidate_sources']:
            original=by_id.get(ref['id'])
            if not original or original['source_key']!=ref['source_key']:raise MaterialError('library.source_unavailable',409)
            if original.get('original_status')=='not_checked':original=catalog.observe(original)
            if ref.get('selection')=='original' and original['digest']!=ref['digest']:
                raise MaterialError('library.candidate_original_review_required',409)
            raw.append(dict(id=ref['id'],digest=original['digest'],scope_id=ref['scope_id'],
                excerpt=ref['excerpt'] if ref.get('selection')=='excerpt' else '',original_reviewed=ref.get('selection')=='original'))
        refs,originals=source_refs(catalog,raw)
        source=next(s for s in catalog.sources if s['id']==doc['source_id'])
        updated=document_from_bytes(source,doc['path'],candidate_text(doc['title'],doc['candidate_note'],refs).encode())
        updated.update(candidate_sources=refs,candidate_note=doc['candidate_note'],category='Plan',original_status='retained')
        result=catalog.archive.capture(originals+[updated],actor=actor,owner=True)
        material=next(m for m in result['materials'] if m['path']==doc['path'])
        graph.put_node('Evidence',dict(kind=KIND,request_id=request_id,actor=actor,request_digest=digest,result=material),{'creator':actor})
        return material


def freshness(document, documents):
    current = {d['id']:d for d in documents}
    result = []
    for ref in document.get('candidate_sources',[]):
        doc = current.get(ref['id'])
        status = ('unavailable' if not doc or doc['source_key'] != ref['source_key'] else
            'changed' if doc['digest'] != ref['digest'] else 'current')
        result.append(dict(id=ref['id'],title=ref['title'],status=status))
    return result


def require_current(document):
    if (document.get('candidate_sources') and not document.get('candidate_freshness')) or any(r['status'] != 'current' for r in document.get('candidate_freshness',[])):
        raise MaterialError('library.candidate_sources_changed',409)
