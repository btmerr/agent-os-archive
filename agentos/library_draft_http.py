"""Preparation routes use the existing browser identity and CSRF boundary."""
from urllib.parse import parse_qs

from .ids import content_digest
from .library_drafts import DraftStore, destinations
from .library_materials import MaterialError, MaterialsCatalog, configured_sources
from .library_review_http import current_document
from .library_reviews import ReviewStore
from .library_source_http import catalog_for


def draft_route(request, service, parsed, match):
    from .server import _owner_actor, _post_ctx, _route_deps
    try:
        document = current_document(service, match.group(1))
        store = DraftStore(service.graph, catalog_for(service).archive.blobs, service=service, canonical=_route_deps(request).canonical_repo_root)
        actor = str(service.graph.scope.principal) if hasattr(service.graph,'scope') else _owner_actor(request) if request.command=='POST' else None
        if parsed.path.endswith('/promotion'):
            return promotion_route(request,service,parsed,document)
        if request.command == 'POST':
            if parsed.path.endswith('/link-existing'):
                from .library_comparison import link_instead
                return request._send_json(link_instead(service.graph,document,_post_ctx(request).body,
                    actor=actor,owner=getattr(request,'_native_browser_owner',True),
                    service=service,canonical=_route_deps(request).canonical_repo_root,
                    refresh_document=lambda: catalog_for(service).refresh(document)))
            return request._send_json(store.save(document, _post_ctx(request).body,
                actor=actor, owner=getattr(request, '_native_browser_owner', True),
                refresh_document=lambda: catalog_for(service).refresh(document)))
        scope = (parse_qs(parsed.query).get('scope') or ['document'])[0]
        if len(scope) > 200:
            raise MaterialError('library.scope_invalid')
        review = ReviewStore(service.graph).latest(document['id'], scope, document['source_key'])
        saved = store.revision(document, scope, parse_qs(parsed.query).get('revision', [None])[0])
        if parsed.path.endswith('/matches'):
            return comparison_matches(request,service,parsed,saved)
        actor = str(getattr(request, '_native_browser_actor', None) or _route_deps(request).ts_identity or 'brian')
        native_scope = getattr(service.graph, 'scope', None)
        namespace = content_digest([str(getattr(native_scope, 'workspace', 'local')),
                                   str(getattr(service.graph, 'project', 'local')), actor])
        request._send_json(dict(draft=store.view(saved, document) if saved else None,
            current_source_digest=document['digest'],
            review=ReviewStore(service.graph,service=service,canonical=_route_deps(request).canonical_repo_root).view(review, document, snapshot=True) if review else None,
            destinations=destinations(service.graph), source_project=str(getattr(service.graph, 'project', 'local')),
            namespace=namespace, viewer=actor, can_edit=getattr(request, '_native_browser_owner', True)))
    except MaterialError as exc:
        request._send_json({'error': exc.code}, status=exc.status)


def promotion_route(request, service, parsed, document):
    from .library_promotion import PromotionStore
    from .server import _owner_actor, _post_ctx, _route_deps, _wake_brain
    from .repo_identity import RepositoryIdentityError
    from .repositories import RepositoryError
    owner=getattr(request,'_native_browser_owner',True)
    actor=str(service.graph.scope.principal) if hasattr(service.graph,'scope') else None
    store=PromotionStore(service,_route_deps(request).canonical_repo_root)
    try:
        if request.command=='POST':
            result=store.promote(document,_post_ctx(request).body,actor=actor or _owner_actor(request),owner=owner,
                refresh_document=lambda: catalog_for(service).refresh(document))
            if not result['already_added']:
                _wake_brain(request)
        else:
            query=parse_qs(parsed.query)
            value=lambda key:(query.get(key) or [''])[0]
            actor=actor or str(getattr(request,'_native_browser_actor',None) or _route_deps(request).ts_identity or 'brian')
            result=store.preview(document,value('scope') or 'document',value('draft_revision'),value('checkout'),actor=actor,owner=owner)
        request._send_json(result)
    except (RepositoryError,RepositoryIdentityError,OSError) as exc:
        raise MaterialError('library.repository_unavailable',409) from exc


def comparison_matches(request, service, parsed, saved):
    from .library_comparison import project_graph, record
    from .library_links import search
    query = parse_qs(parsed.query)
    value = lambda key:(query.get(key) or [''])[0]
    if not saved or value('draft_revision')!=saved.id:
        raise MaterialError('library.draft_changed',409)
    graph = project_graph(service.graph,saved.payload['project_id'])
    if value('record_id'):
        item = record(graph,value('record_id'))
        if value('digest') and value('digest')!=item['digest']:
            raise MaterialError('library.comparison_record_changed',409)
        return request._send_json(dict(record=item))
    result = search(graph,value('q'),value('kind'),value('cursor'),full_match=True)
    for item in result['items']:
        item['project_id'] = saved.payload['project_id']
        item.pop('href',None)
    request._send_json({**result,'project_name':saved.payload['project_name']})
