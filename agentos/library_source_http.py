"""Authenticated source capture/import and retained-original delivery."""
import json
import re
from urllib.parse import parse_qs,quote
from uuid import UUID

from .ids import content_digest,utc_now
from .library_materials import MaterialError,MaterialsCatalog,configured_sources
from .library_source_registry import owner,register_snapshot,revoke_snapshot


def catalog_for(service):
    persistence=getattr(service,'_native_reconcile',None)
    blobs=persistence.__self__.blobs if persistence else None
    return MaterialsCatalog(configured_sources(service),service.graph,blobs)


def routes(method):
    from .server import _AUTH_AGENT,_AUTH_BROWSER
    rows=[]
    for prefix,auth in (('/api/v1/library',_AUTH_BROWSER),('/api/agent/v1/library',_AUTH_AGENT)):
        paths=(r'/sources',r'/organization',r'/work-references',r'/sections',r'/sections/([^/]+)',r'/materials/([^/]+)/history',r'/materials/([^/]+)/original',r'/imports/([^/]+)') if method=='GET' else (
            '/collections','/candidates','/candidates/recheck','/sections/attach',
            '/sources/refresh','/sources/snapshot','/sources/record',r'/sources/([^/]+)/remove',
            '/imports/begin','/imports/chunk','/imports/complete','/imports/cancel')
        rows.extend((method,re.compile(prefix+p),source_route,auth) for p in paths)
    return rows


def source_route(request,service,parsed,match):
    from .server import _post_ctx,_route_deps
    def respond(value,status=200):
        if request.command=='POST' and parsed.path.startswith('/api/agent/v1/'):
            ctx=_post_ctx(request);ctx.result,ctx.result_status=value,status
        else:request._send_json(value,status=status)
    def credential_owner():
        if parsed.path.startswith('/api/agent/v1/') and request.command=='POST':
            return _post_ctx(request).principal.owner
        return getattr(request,'_native_browser_owner',True)
    try:
        catalog=catalog_for(service);query=parse_qs(parsed.query)
        value=lambda k:(query.get(k) or [''])[0]
        path=parsed.path
        if request.command=='GET':
            if path.endswith('/organization'):
                from .library_organization import collections
                try:owner(service.graph);editable=credential_owner()
                except MaterialError:editable=False
                return respond(dict(collections=collections(catalog),can_edit=editable,
                    namespace=content_digest([str(getattr(service.graph,'project','local')),str(getattr(getattr(service.graph,'scope',None),'principal','local'))])))
            if '/sections' in path:
                from .library_sections import read,search
                if match.groups():return respond(read(catalog,match.group(1)))
                return respond(search(catalog,query=value('q'),include=value('include'),offset=value('offset')))
            if path.endswith('/work-references'):
                from .library_work_references import references
                return respond(dict(references=references(service,catalog,value('target'))))
            if path.endswith('/sources'):
                docs,coverage=catalog.scan()
                from .library_capture import observations
                saved=observations(catalog)
                coverage=[{**row,'capture':saved.get(row['id'])} for row in coverage]
                from .library_promotion_context import repositories
                choices=repositories(service,service.graph,_route_deps(request).canonical_repo_root)
                try:owner(service.graph);can_import=credential_owner()
                except MaterialError:can_import=False
                return respond(dict(sources=coverage,repositories=choices,can_import=can_import,
                    namespace=content_digest([str(getattr(service.graph,'project','local')),str(getattr(getattr(service.graph,'scope',None),'principal','local'))]),
                    limits={'original_bytes':16*1024*1024,'chunk_bytes':262144}))
            if '/imports/' in path:
                from .library_imports import LibraryImports
                return respond(LibraryImports(service,catalog.sources,catalog.archive.blobs).status(match.group(1)))
            ident=match.group(1)
            if not re.fullmatch('[0-9a-f]{32}',ident):raise MaterialError('library.invalid_reference')
            if path.endswith('/history'):
                versions=catalog.archive.history(ident)
                canonical=versions[0]['id'] if versions else ident
                return respond(dict(versions=versions,reviews=catalog.archive.review_snapshots(canonical),aliases=catalog.archive.locations(canonical)))
            doc=catalog.get(ident,value('digest'))
            body=doc.get('original_bytes')
            if body is None and doc.get('retained'):body=catalog.archive.original(ident,value('digest'))
            if body is None:body=doc['raw'].encode('utf-8')
            # Download-only originals cannot execute as part of the Library origin.
            request.send_response(200);request.send_header('Content-Type','application/octet-stream')
            request.send_header('Content-Disposition',"attachment; filename*=UTF-8''"+quote(doc['path'].split('/')[-1],safe=''))
            request.send_header('X-Content-Type-Options','nosniff');request.send_header('Cache-Control','no-store')
            request.send_header('Content-Length',str(len(body)));request.end_headers();request.wfile.write(body);return
        if not credential_owner():raise MaterialError('library.source_owner_required',403)
        actor=owner(service.graph);body=_post_ctx(request).body
        if path.endswith('/sections/attach'):
            from .library_sections import attach
            return respond(attach(service,catalog,body,actor))
        if path.endswith('/collections'):
            from .library_organization import save_collection
            return respond(save_collection(service,catalog,body))
        if path.endswith('/candidates'):
            from .library_candidates import prepare
            return respond(prepare(service,catalog,body))
        if path.endswith('/candidates/recheck'):
            from .library_candidates import recheck
            return respond(recheck(service,catalog,body))
        if path.endswith('/sources/refresh'):
            from .library_capture import capture_page
            with service.graph.transaction():
                catalog=catalog_for(service)
                result=capture_page(service,catalog,body)
            return respond(result)
        if path.endswith('/sources/snapshot'):
            with service.graph.transaction():
                source=register_snapshot(service,_route_deps(request).canonical_repo_root,body)
                from .library_source_adapters import scan_source
                docs,coverage=scan_source(source);catalog=catalog_for(service)
                result=catalog.archive.capture(docs,actor=actor,owner=True)
            return respond({**result,'source':source,'coverage':coverage})
        if path.endswith('/sources/record'):
            return respond(capture_record(service,catalog,body,actor))
        if path.endswith('/remove'):
            if body:raise MaterialError('library.source_fields_invalid')
            return respond(revoke_snapshot(service,match.group(1)))
        from .library_imports import LibraryImports
        imports=LibraryImports(service,catalog.sources,catalog.archive.blobs)
        return respond(getattr(imports,path.rsplit('/',1)[-1])(body))
    except MaterialError as exc:respond({'error':exc.code},exc.status)


def capture_record(service,catalog,body,actor):
    from .library_source_adapters import document_from_bytes
    from .storage.node_reads import iter_select
    if set(body)!={'record_id','request_id'} or any(not isinstance(v,str) for v in body.values()):
        raise MaterialError('library.record_fields_invalid')
    try:UUID(body['request_id'])
    except ValueError as exc:raise MaterialError('library.request_id_invalid') from exc
    graph=service.graph;node=graph.get(body['record_id'])
    if node is None or node.type not in ('Conversation','Idea','Decision','Memory'):
        raise MaterialError('library.record_unavailable',404)
    request_digest=content_digest(body)
    with graph.transaction():
        prior=next(iter_select(graph,'Evidence',payload={'kind':'library.record_capture','request_id':body['request_id'],'actor':actor}),None)
        if prior:
            if prior.payload['request_digest']!=request_digest:raise MaterialError('library.request_conflict',409)
            return prior.payload['result']
        node=graph.head_of(node.id);p=node.payload
        fields={k:p[k] for k in ('title','text','goal','question','answer','options','turns','work_revision','summary','status') if k in p}
        text='# '+str(p.get('title') or p.get('question') or node.type+' record')[:200]+'\n\n'
        text+='Retained '+node.type+' record '+node.id+' at version '+node.digest+'.\n\n'
        text+='```json\n'+json.dumps(fields,ensure_ascii=False,indent=2)+'\n```\n'
        if len(text.encode())>512*1024:raise MaterialError('library.record_too_large',409)
        source=next(s for s in catalog.sources if s['id']=='record-snapshots')
        doc=document_from_bytes(source,node.type+'/'+body['record_id']+'.md',text.encode())
        doc.update(record_id=node.id,record_digest=node.digest,original_status='retained')
        result=catalog.archive.capture([doc],actor=actor,owner=True)
        graph.put_node('Evidence',dict(kind='library.record_capture',request_id=body['request_id'],actor=actor,
            request_digest=request_digest,result=result),{'creator':actor})
        return result
