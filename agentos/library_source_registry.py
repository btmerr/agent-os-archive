"""Owner-registered snapshot sources within existing project checkout authority."""
from pathlib import Path
import re
from uuid import UUID

from .ids import content_digest, utc_now
from .library_materials import MaterialError
from .storage.node_reads import iter_select

KIND='library.source_registration'


def owner(graph):
    if not hasattr(graph,'database'):raise MaterialError('library.native_archive_required',503)
    with graph.database.read_snapshot(graph.scope) as conn:
        row=conn.execute('SELECT role FROM memberships WHERE workspace_id=%s AND project_id=%s AND principal_id=%s',
            (graph.scope.workspace,graph.project,graph.scope.principal)).fetchone()
        if not row or row['role']!='owner':raise MaterialError('library.source_owner_required',403)
    return str(graph.scope.principal)


def augment_sources(service,sources):
    graph=service.graph
    if not hasattr(graph,'database'):return sources
    result=list(sources)
    ids={s['id'] for s in sources}
    for ident,name,mode in (('private-imports','Imported files','import'),('record-snapshots','Saved record snapshots','graph')):
        if ident not in ids:
            result.append(dict(id=ident,name=name,mode=mode,root=str(Path(service.state_root)/ident)))
    seen=set()
    host=getattr(getattr(service,'registry',None),'host',None) or getattr(graph,'runtime_config',{}).get('host')
    with graph.database.read_snapshot(graph.scope) as conn:
        roots={r['root'] for r in conn.execute('SELECT root FROM checkouts WHERE workspace_id=%s AND project_id=%s AND host_id=%s',
            (graph.scope.workspace,graph.project,host))}
    for node in iter_select(graph,'Evidence',payload={'kind':KIND},insertion_order=True):
        p=node.payload;ident=p['source']['id']
        if ident in seen or ident in ids:continue
        seen.add(ident)
        if p['active'] and p['source']['root'] in roots:result.append(p['source'])
    return result


def register_snapshot(service,canonical,body):
    from .library_promotion_context import repositories
    from .library_source_adapters import git
    graph=service.graph;actor=owner(graph)
    if set(body)!={'request_id','checkout','ref','name'} or any(not isinstance(v,str) for v in body.values()):
        raise MaterialError('library.snapshot_fields_invalid')
    try:body={**body,'request_id':str(UUID(body['request_id']))}
    except ValueError as exc:raise MaterialError('library.request_id_invalid') from exc
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_./-]{0,199}',body['ref']) or not 1<=len(body['name'].strip())<=100:
        raise MaterialError('library.snapshot_invalid')
    digest=content_digest(body)
    with graph.transaction():
        prior=next(iter_select(graph,'Evidence',payload={'kind':KIND,'request_id':body['request_id'],'actor':actor}),None)
        if prior:
            if prior.payload['request_digest']!=digest:raise MaterialError('library.request_conflict',409)
            return prior.payload['source']
        from .library_materials import configured_sources
        if len(configured_sources(service))>=20:
            raise MaterialError('library.source_limit_reached',409)
        checkout=next((r for r in repositories(service,graph,canonical) if r['id']==body['checkout']),None)
        if checkout is None:raise MaterialError('library.repository_unavailable',403)
        commit=git(checkout['root'],'rev-parse','--verify','--end-of-options',body['ref']+'^{commit}').decode().strip()
        if not re.fullmatch('[0-9a-f]{40,64}',commit):raise MaterialError('library.snapshot_invalid')
        source=dict(id='snapshot-'+body['request_id'].replace('-',''),name=body['name'].strip(),mode='git_snapshot',
            root=checkout['root'],ref=commit,requested_ref=body['ref'],
            observed_at=int(git(checkout['root'],'show','-s','--format=%ct',commit).decode().strip()))
        graph.put_node('Evidence',dict(kind=KIND,source=source,active=True,actor=actor,
            request_id=body['request_id'],request_digest=digest,saved_at=utc_now()),{'creator':actor})
        return source


def revoke_snapshot(service,ident):
    graph=service.graph;actor=owner(graph)
    with graph.transaction():
        prior=next((n for n in iter_select(graph,'Evidence',payload={'kind':KIND},insertion_order=True) if n.payload['source']['id']==ident),None)
        if prior is None:raise MaterialError('library.source_unavailable',404)
        if prior.payload['active']:
            graph.put_node('Evidence',{**prior.payload,'active':False,'actor':actor,'saved_at':utc_now()}, {'creator':actor})
    return dict(source_id=ident,active=False,retained=True)
