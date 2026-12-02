"""Scoped comparison and durable review links without changing matched work."""
import json
from uuid import UUID

from .ids import content_digest, utc_now
from .library_materials import MaterialError
from .library_reviews import RELATIONS, ReviewStore
from .storage.node_reads import iter_select

LINK_KIND = 'library.existing_idea_link'
LINK_REQUEST_KIND = 'library.existing_idea_link_request'
DETAIL_FIELDS = ('title', 'text', 'goal', 'summary', 'question', 'success_criteria', 'included_scope', 'excluded_scope', 'turns')


def project_graph(graph, project_id, *, owner=True):
    try:
        project = UUID(project_id)
    except (ValueError, TypeError, AttributeError) as exc:
        raise MaterialError('library.comparison_project_unavailable', 403) from exc
    from .storage.project_graph import ProjectGraph
    from .storage.query_documents import read_scope
    with read_scope(graph) as conn:
        member = conn.execute('SELECT role FROM memberships WHERE workspace_id=%s '
            'AND project_id=%s AND principal_id=%s',
            (graph.scope.workspace, project, graph.scope.principal)).fetchone()
    if not member or (owner and member['role'] != 'owner'):
        raise MaterialError('library.comparison_project_unavailable', 403)
    return ProjectGraph(graph.database, graph.scope, project)


def record(graph, ident):
    if not isinstance(ident, str) or len(ident) > 100:
        raise MaterialError('library.link_unavailable', 404)
    from .storage.query_documents import read_scope
    payload = "coalesce(query_payload,convert_from(payload,'UTF8')::jsonb)"
    columns = ','.join(f"left({payload}->>'{key}',8000) AS {key}" for key in DETAIL_FIELDS)
    truncated = ' OR '.join(f"length({payload}->>'{key}')>8000" for key in DETAIL_FIELDS)
    with read_scope(graph) as conn:
        row = conn.execute(f"SELECT id,type,digest,{columns},coalesce((SELECT m.state FROM missions m "
            f"WHERE m.workspace_id=n.workspace_id AND m.project_id=n.project_id AND m.id=n.id),{payload}->>'status') AS status,"
            f"({truncated}) AS truncated,EXISTS(SELECT 1 FROM graph_edges e WHERE "
            "e.workspace_id=n.workspace_id AND e.project_id=n.project_id AND e.dst=n.id "
            "AND e.type='supersedes' AND e.kind='asserted') AS superseded FROM graph_nodes n "
            "WHERE workspace_id=%s AND project_id=%s AND id=%s AND type=ANY(%s)",
            (graph.scope.workspace,graph.project,ident,['Idea','Conversation','Mission'])).fetchone()
    if row is None:
        raise MaterialError('library.link_unavailable', 404)
    title = next((row[k] for k in ('title','goal','text','question') if row[k]), ident).splitlines()[0][:220]
    sections = []
    for key in DETAIL_FIELDS[1:]:
        value = row[key]
        if not value:
            continue
        try:
            parsed = json.loads(value)
            if isinstance(parsed,list):
                value = '\n'.join(str(v.get('text','')) if key=='turns' and isinstance(v,dict) else str(v) for v in parsed)
        except (ValueError, TypeError):
            pass
        sections.append(dict(label={'text':'Description','goal':'Outcome','turns':'Conversation'}.get(key,key.replace('_',' ').capitalize()), text=value))
    return dict(id=row['id'], project_id=str(graph.project), title=title,
        kind={'Idea':'Idea','Conversation':'Work','Mission':'Build'}[row['type']], digest=row['digest'],
        status='Superseded record' if row['superseded'] else (row['status'] or '').replace('_',' ').capitalize(),
        superseded=bool(row['superseded']), sections=sections, truncated=bool(row['truncated']))


def selected_records(graph, project_id, raw):
    if not isinstance(raw,list) or len(raw)>12:
        raise MaterialError('library.comparison_selection_invalid')
    target = project_graph(graph,project_id)
    result, seen = [], set()
    for item in raw:
        if (not isinstance(item,dict) or set(item)!={'id','project_id','digest','relation'}
                or item['project_id']!=project_id or not isinstance(item['id'],str)
                or item['relation'] not in RELATIONS or item['id'] in seen):
            raise MaterialError('library.comparison_selection_invalid')
        current = record(target,item['id'])
        if current['digest']!=item['digest'] or current['superseded']:
            raise MaterialError('library.comparison_record_changed',409)
        result.append(dict(item));seen.add(item['id'])
    return result


def selected_views(graph, refs, *, details=False):
    result = []
    for ref in refs:
        try:
            current = record(project_graph(graph,ref['project_id'],owner=False),ref['id'])
            result.append({**ref,**{k:current[k] for k in ('title','kind','status')},
                'changed':current['digest']!=ref['digest'] or current['superseded'],
                **({'href':'/work#/'+{'Idea':'work/idea-','Work':'work/conversation-','Build':'builds/'}[current['kind']]+current['id']}
                   if ref['project_id']==str(graph.project) else {}),
                **({'sections':current['sections'],'truncated':current['truncated']} if details else {})})
        except MaterialError:
            result.append({**ref,'title':'Related record unavailable','kind':'Record','status':'Unavailable','unavailable':True})
    return result


def review_links(graph, document, scope):
    rows = iter_select(graph,'Evidence',payload=dict(kind=LINK_KIND,material_id=document['id'],
        source_key=document['source_key'],scope_id=scope),insertion_order=True)
    result = []
    for node in rows:
        p = node.payload
        result.append(dict(id=node.id,review_id=p['review_id'],note=p['note'],saved_at=p['saved_at'],
            linked_by=p['linked_by'],target=selected_views(graph,[p['target']],details=True)[0]))
        if len(result)==20:
            break
    return result


def link_instead(graph, document, body, *, actor, owner, refresh_document=None, service=None, canonical=lambda root:root):
    from .library_drafts import DraftStore
    required = {'request_id','source_key','scope_id','base_draft_id','review_id','target','note'}
    if not isinstance(body,dict) or set(body)!=required:
        raise MaterialError('library.comparison_fields_invalid')
    try:
        UUID(body['request_id'])
    except (ValueError, TypeError, AttributeError) as exc:
        raise MaterialError('library.request_id_invalid') from exc
    if (not isinstance(body['note'],str) or not body['note'].strip() or len(body['note'])>3000
            or any(not isinstance(body[k],str) or len(body[k])>200
                   for k in ('source_key','scope_id','base_draft_id','review_id'))):
        raise MaterialError('library.comparison_invalid')
    if owner is not True or not actor:
        raise MaterialError('library.draft_owner_required',403)
    digest = content_digest(dict(body=body,material=document['id'],actor=actor))
    # Graph writes and catalog membership changes share the workspace head lock.
    with graph.lock, graph.transaction():
        source_id = str(graph.project)
        project_graph(graph,source_id)
        if actor!=str(graph.scope.principal):
            raise MaterialError('library.draft_owner_required',403)
        if refresh_document:
            document = refresh_document()
        if body['source_key']!=document['source_key']:
            raise MaterialError('library.source_changed',409)
        prior = next(iter_select(graph,'Evidence',payload=dict(kind=LINK_KIND,
            request_id=body['request_id'],linked_by=actor)),None)
        prior = prior or next(iter_select(graph,'Evidence',payload=dict(kind=LINK_REQUEST_KIND,
            request_id=body['request_id'],linked_by=actor)),None)
        if prior:
            if prior.payload['request_digest']!=digest:
                raise MaterialError('library.request_conflict',409)
            return dict(link_id=prior.payload.get('link_id',prior.id),already_linked=True)
        draft = DraftStore(graph).latest(document,body['scope_id'])
        if not draft or draft.id!=body['base_draft_id']:
            raise MaterialError('library.draft_changed',409)
        p = draft.payload
        review = ReviewStore(graph).latest(document['id'],body['scope_id'],document['source_key'])
        if (not review or review.id!=body['review_id'] or p['review_id']!=review.id
                or review.payload['disposition']!='worth_pursuing' or p['source_digest']!=document['digest']):
            raise MaterialError('library.draft_review_stale',409)
        refs = selected_records(graph,p['project_id'],[body['target']])
        target = record(project_graph(graph,p['project_id']),refs[0]['id'])
        from .library_candidates import require_current
        require_current(document)
        if review.payload.get('agent_proposal'):
            from .library_evidence_freshness import saved_status, require_current as require_evidence
            require_evidence(saved_status(graph,review.payload['agent_proposal'],service=service,canonical=canonical))
        key = content_digest([p['draft_id'],review.id,refs[0]])
        existing = next(iter_select(graph,'Evidence',payload=dict(kind=LINK_KIND,link_key=key)),None)
        if existing:
            receipt = graph.put_node('Evidence',dict(kind=LINK_REQUEST_KIND,request_id=body['request_id'],
                request_digest=digest,linked_by=actor,link_id=existing.id,saved_at=utc_now()),{'creator':actor})
            graph.put_edge(receipt.id,existing.id,'derived_from')
            return dict(link_id=existing.id,already_linked=True)
        node = graph.put_node('Evidence',dict(kind=LINK_KIND,material_id=document['id'],
            source_key=document['source_key'],scope_id=body['scope_id'],review_id=review.id,
            draft_id=p['draft_id'],draft_revision=draft.id,target=refs[0],note=body['note'].strip(),
            request_id=body['request_id'],request_digest=digest,link_key=key,linked_by=actor,saved_at=utc_now()),
            {'creator':actor})
        graph.put_edge(node.id,review.id,'derived_from')
        target_graph=project_graph(graph,p['project_id'])
        reference=target_graph.put_node('Evidence',dict(kind='library.attachment_origin',
            source_project_id=source_id,link_id=node.id,target_id=refs[0]['id']),{'creator':actor})
        target_graph.put_edge(refs[0]['id'],reference.id,'derived_from')
        return dict(link_id=node.id,already_linked=False)
