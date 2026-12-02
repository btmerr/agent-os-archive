"""Browser-only review operations, under existing identity and CSRF checks."""
from urllib.parse import parse_qs
from contextlib import nullcontext

from .library_materials import MaterialError, MaterialsCatalog, configured_sources
from .library_reviews import KIND, ReviewStore, linked_work, sections
from .ids import content_digest
from .storage.node_reads import select


def current_document(service, ident):
    from .library_source_http import catalog_for
    catalog=catalog_for(service)
    docs, _ = catalog.scan()
    document = next((d for d in docs if d['id'] == ident), None)
    if document is None and catalog.archive:
        aliases=catalog.archive.aliases()
        ids={v for (_,_,alias),v in aliases.items() if alias==ident}
        document=next((d for d in docs if d['id'] in ids),None)
    if document is None:
        raise MaterialError('library.source_unavailable', 404)
    if document.get('original_status')=='not_checked':document=catalog.observe(document)
    return document


def get_reviews(request, service, parsed, match):
    if '/idea-draft' in parsed.path:
        from .library_draft_http import draft_route
        return draft_route(request, service, parsed, match)
    query = parse_qs(parsed.query, keep_blank_values=True)
    value = lambda key: (query.get(key) or [''])[0]
    try:
        from .server import _route_deps
        from .library_source_http import catalog_for
        store = ReviewStore(service.graph,blobs=catalog_for(service).archive.blobs,
            service=service,canonical=_route_deps(request).canonical_repo_root)
        if parsed.path.endswith('/links'):
            return request._send_json(linked_work(service.graph, value('q'), value('kind'), value('cursor')))
        document = current_document(service, match.group(1))
        scope_id = value('scope') or 'document'
        available = sections(document)
        seen, reviewed_scopes = set(), []
        for node in store.records(document['id']):
            p = node.payload
            if p['source_key'] != document['source_key'] or p['scope_id'] in seen:
                continue
            seen.add(p['scope_id'])
            reviewed_scopes.append(dict(id=p['scope_id'],title=p['scope_title'],
                status='source_changed' if p['source_digest'] != document['digest'] else p['disposition']))
            if not any(s['id'] == p['scope_id'] for s in available):
                available.append(dict(id=p['scope_id'],title='Removed section: '+p['scope_title'],text=None,missing=True))
        from .server import _route_deps
        actor = str(getattr(request, '_native_browser_actor', None)
                    or _route_deps(request).ts_identity or 'brian')
        namespace = content_digest([str(getattr(getattr(service.graph, 'scope', None), 'workspace', 'local')),
                                    str(getattr(service.graph, 'project', 'local')), actor])
        records = select(service.graph, 'Evidence', payload={'kind': KIND,
                         'material_id': document['id'], 'scope_id': scope_id,
                         'source_key': document['source_key']},
                         insertion_order=True, limit=21)
        records = [n for n in records if n.payload['source_key'] == document['source_key']]
        from .library_drafts import DraftStore
        from .library_comparison import review_links
        prepared = DraftStore(service.graph).latest(document, scope_id)
        request._send_json(dict(
            linked_ideas=review_links(service.graph,document,scope_id),
            has_idea_draft=prepared is not None,
            source_digest=document['digest'], title=document['title'],
            source_condition=document.get('original_status','available'),
            original_review_required=document.get('reviewable') is False,
            original_url=f"/api/v1/library/materials/{document['id']}/original?digest={document['digest']}" if not document.get('snapshot_only') else None,
            scopes=available, reviewed_scopes=reviewed_scopes,
            current=store.view(records[0], document, snapshot=True) if records else None,
            history=[store.view(n, document) for n in records[:20]],
            history_truncated=len(records) > 20,
            draft_namespace=namespace,
            viewer=actor, can_review=getattr(request, '_native_browser_owner', True) and not document.get('snapshot_only',False),
            can_agent_review=getattr(request,'_native_browser_owner',True) and document.get('reviewable',True),
        ))
    except (MaterialError, ValueError) as exc:
        request._send_json({'error': getattr(exc, 'code', 'library.review_query_invalid')},
                           status=getattr(exc, 'status', 400))


def post_review(request, service, _parsed, match):
    if '/idea-draft' in _parsed.path:
        from .library_draft_http import draft_route
        return draft_route(request, service, _parsed, match)
    from .server import _owner_actor, _post_ctx, _route_deps
    from .library_source_http import catalog_for
    try:
        document = current_document(service, match.group(1))
        native = getattr(service, '_native_reconcile', None)
        blobs = native.__self__.blobs if native else None
        with service.graph.transaction() if blobs is not None else nullcontext():
            result = ReviewStore(service.graph, blobs=blobs, service=service,canonical=_route_deps(request).canonical_repo_root).save(document, _post_ctx(request).body,
                actor=_owner_actor(request), owner=getattr(request, '_native_browser_owner', True),
                refresh_document=lambda: catalog_for(service).refresh(document))
            if blobs is not None and not result['already_saved']:
                catalog=catalog_for(service);current=catalog.refresh(document)
                if current['digest']!=result['review']['source_digest']:
                    raise MaterialError('library.source_changed',409)
                catalog.archive.capture([current],actor=str(service.graph.scope.principal),owner=True)
        request._send_json(result)
    except MaterialError as exc:
        request._send_json({'error': exc.code}, status=exc.status)
