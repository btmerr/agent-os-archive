"""Read-only search across product projections and authorized Library sections.

Only metadata is returned. Catalog bodies are used internally for current section
search and local asset links, never copied into the response or persisted.
"""
from collections import Counter
import posixpath
import re
from types import SimpleNamespace
from urllib.parse import unquote, urlsplit

from . import build_product, library_product, library_sections, product_core, work_product
from .library_materials import MaterialError
from .library_source_registry import KIND as REGISTRATION
from .storage.node_reads import iter_select


def _integer(value, default, name, minimum):
    try:
        parsed = int(default if value in (None, '') else value)
        if parsed < minimum:
            raise ValueError
        return parsed
    except (TypeError, ValueError) as exc:
        raise MaterialError('search.' + name + '_invalid') from exc


def _pages(product, key):
    cursor = None
    while True:
        page = product.list(limit=product_core.MAX_LIMIT, cursor=cursor)
        yield from page[key]
        cursor = page['pagination'].get('next_cursor')
        if not cursor:
            break


def _row(record, group, kind, state, repository=None):
    ident = str(record.get('work_id') or record.get('id') or '')
    return dict(id=ident, short_id=ident[-8:], title=str(record.get('title') or ''),
        repository=repository or (record['repository'] if 'repository' in record else None)
        or product_core.repository(),
        state=state, type=kind, group=group,
        recorded_at=_recorded_at(record),
        freshness='fresh', retained=False, accepted=False, assets=[], sections=[])


def _recorded_at(record):
    return next((record[key] for key in ('recorded_at', 'captured_at', 'accepted_at',
        'updated_at', 'modified_at') if record.get(key)), '')


def _knowledge(service):
    # The Library list facade has no cursor; reuse its per-record projection
    # over the same scoped, paged current-Memory reader instead of truncating.
    for node in iter_select(service.graph, 'Memory'):
        if service.graph.neighbors(node.id, edge_type='supersedes', direction='in'):
            continue
        projected = library_product.project_knowledge(dict(node.payload,
            memory_id=node.id, created_at=node.created_at))
        projected['title'] = projected['statement']
        row = _row(projected, 'Library', 'knowledge', 'retained')
        row['retained'] = True
        yield row


def _registrations(service):
    latest = {}
    for node in iter_select(service.graph, 'Evidence', payload={'kind': REGISTRATION},
                            insertion_order=True):
        latest.setdefault(node.payload['source']['id'], node.payload)
    return latest


def _catalog_snapshot(service, catalog):
    registrations = _registrations(service)
    try:
        documents, coverage = catalog.scan()
    except (MaterialError, OSError):
        documents, coverage = [], [dict(id='library', status='unavailable')]
    sources = {s['id']: s for s in catalog.sources}
    reports = {s['id']: s for s in coverage}
    for ident, registration in registrations.items():
        if not registration['active'] or ident not in sources:
            status = 'unavailable' if registration['active'] else 'revoked'
            reports[ident] = dict(id=ident, status=status)
            sources.setdefault(ident, registration['source'])
    for document in documents:
        if document.get('source_id') not in sources:
            reports.setdefault(document.get('source_id'), dict(status='unavailable'))
    return documents, sources, reports


def _freshness(document, reports):
    source = reports.get(document.get('source_id'), {})
    values = {document.get('freshness'), document.get('original_status'), source.get('status')}
    if 'revoked' in values or document.get('revoked'):
        return 'revoked'
    if values & {'unavailable', 'missing'}:
        return 'unavailable'
    if _stale(document, source, values):
        return 'stale'
    return 'fresh'


def _stale(document, source, values):
    candidate = document.get('candidate_freshness') or []
    return (any(ref.get('status') != 'current' for ref in candidate)
        or bool(values & {'stale', 'changed', 'not_checked'})
        or document.get('snapshot_only') or source.get('remaining') or source.get('error'))


def _material_repository(document, source):
    repo = ((document['repository'] if 'repository' in document else None)
            or (source['repository'] if 'repository' in source else None))
    if isinstance(repo, dict):
        return product_core.repository(repo.get('root'), repo.get('slug'))
    root = document.get('repo_root') or source.get('repo_root')
    if not root and source.get('mode') in ('tracked', 'worktree', 'git_snapshot'):
        root = source.get('root')
    return product_core.repository(root)


def _asset_type(document):
    mime = document.get('mime_type') or ''
    if mime.startswith('image/') or document.get('format') == 'image':
        return 'image'
    return 'document'


def _materials(documents, sources, reports):
    rows = []
    for document in documents:
        retained = bool(document.get('retained'))
        state = 'retained' if retained else 'candidate'
        row = _row(document, 'Library', _asset_type(document), state,
            _material_repository(document, sources.get(document.get('source_id'), {})))
        row.update(retained=retained, freshness=_freshness(document, reports),
            source_id=document.get('source_id'), path=document.get('path', ''))
        rows.append(row)
    return rows


def _sections(documents, query):
    snapshot = SimpleNamespace(scan=lambda: (documents, []))
    offset = 0
    while True:
        page = library_sections.search(snapshot, query=query, include='all', offset=offset)
        yield from page['sections']
        offset = page['next_offset']
        if offset is None:
            break


def _section_hits(documents, rows, query):
    fresh = {row['id'] for row in rows if row['freshness'] == 'fresh'}
    permitted = [doc for doc in documents if doc['id'] in fresh]
    hits = {}
    for section in _sections(permitted, query):
        matches = hits.setdefault(section['material_id'], [])
        if len(matches) < 3:
            matches.append({key: section[key] for key in ('id', 'heading', 'path', 'digest')})
    return hits


def _acceptances(service, builds):
    seen = set()
    for node in library_product._acceptance_markers(service.graph):
        superseded = service.graph.neighbors(node.id, edge_type='supersedes', direction='in')
        if node.id in seen or superseded:
            continue
        seen.add(node.id)
        payload = node.payload
        build_id = payload.get('source_build_id') or payload.get('build_id') or payload.get('mission_id')
        if build_id in builds:
            builds[build_id]['accepted'] = True
        if library_product._is_visual_acceptance(service.graph, node):
            _accept_visual(service, node, builds)


def _accept_visual(service, node, builds):
    visual = library_product.project_visual(service.graph, node)
    if visual is None:
        return
    parent = builds.get(visual['source_build']['id'])
    if parent is None:
        parent = _row(dict(id='result-' + visual['id'], title=visual['title'],
            accepted_at=visual['accepted_at']), 'Library', 'result', 'accepted')
        builds[parent['id']] = parent
    parent['accepted'] = True
    asset = _row(visual, parent['group'], 'image', 'accepted', parent['repository'])
    asset.update(accepted=True, freshness=parent['freshness'])
    if asset['id'] not in {a['id'] for a in parent['assets']}:
        parent['assets'].append(asset)


def _linked_parents(documents, rows):
    locations = {(d.get('source_id'), d.get('path')): d['id'] for d in documents}
    parents = {}
    by_id = {r['id']: r for r in rows}
    for document in documents:
        if by_id[document['id']]['freshness'] != 'fresh':
            continue
        raw = document.get('raw') or ''
        for target in re.findall(r'!?\[[^\]]*\]\(([^\s)]+)(?:\s+[^)]*)?\)', raw):
            child = _local_asset(document, target, locations)
            if child and child != document['id']:
                parents.setdefault(child, document['id'])
    return parents


def _local_asset(document, target, locations):
    url = urlsplit(target)
    if url.scheme or url.netloc or not url.path:
        return None
    path = posixpath.normpath(posixpath.join(posixpath.dirname(document['path']), unquote(url.path)))
    return locations.get((document.get('source_id'), path))


def _parent_id(document, links):
    return (document.get('parent_material_id') or document.get('parent_build_id')
        or document.get('source_build_id') or document.get('parent_id') or links.get(document['id']))


def _nest(documents, materials, builds):
    links = _linked_parents(documents, materials)
    by_id = {row['id']: row for row in materials}
    by_id.update(builds)
    parents = {doc['id']: _parent_id(doc, links) for doc in documents}
    nested = set()
    for row in materials:
        parent = _root_parent(row['id'], parents, by_id)
        if parent is None and row['type'] == 'image':
            parent = _asset_group(row, by_id, builds)
        if parent is not None:
            parent['freshness'] = max((parent['freshness'], row['freshness']), key=_freshness_rank)
            parent['assets'].append(row)
            nested.add(row['id'])
    return [row for row in materials if row['id'] not in nested]


def _freshness_rank(value):
    return {'fresh': 0, 'stale': 1, 'unavailable': 2, 'revoked': 3}[value]


def _asset_group(row, by_id, builds):
    key = 'assets-' + str(row.get('source_id') or 'library')
    parent = by_id.get(key)
    if parent is None:
        parent = _row(dict(id=key, title='Supporting assets'), 'Library', 'assets',
            'retained' if row['retained'] else 'candidate', row['repository'])
        by_id[key] = parent
        builds[key] = parent
    return parent


def _root_parent(ident, parents, rows):
    seen = {ident}
    current = parents.get(ident)
    parent = None
    while current in rows:
        if current in seen:
            return None
        seen.add(current)
        parent = rows[current]
        current = parents.get(current)
    return parent


def _matches(row, terms, section_hits):
    text = ' '.join((row['title'], row['id'], row.get('path', ''))).casefold()
    return all(term in text for term in terms) or row['id'] in section_hits


def _filter(row, repository, state, kind):
    repo = row['repository']
    return (not repository or repository in (repo['root'], repo['slug'])) and (
        not state or row['state'] == state) and (not kind or row['type'] == kind)


def _rank(row, query):
    titles = [row['title'].casefold()] + [a['title'].casefold() for a in row['assets']]
    title_rank = 2 if query in titles else int(any(query in title for title in titles))
    preferred = row['retained'] or row['accepted'] or any(a['retained'] or a['accepted'] for a in row['assets'])
    return preferred, title_rank, row['recorded_at'], row['id']


def _counts(rows):
    return dict(repository=dict(Counter(row['repository']['root'] or row['repository']['slug'] or 'unknown'
                for row in rows)), state=dict(Counter(row['state'] for row in rows)),
        type=dict(Counter(row['type'] for row in rows)))


def _unavailable(reports, sources, repository):
    for ident, report in reports.items():
        repo = _material_repository({}, sources.get(ident, {}))
        if repository and repo['root'] and repository not in (repo['root'], repo['slug']):
            continue
        if report.get('status') in ('unavailable', 'revoked'):
            return True
    return False


def _select(rows, terms, hits, repository, state, kind):
    def included(row):
        records = [row] + row['assets']
        return (any(_filter(r, repository, state, kind) for r in records)
            and any(_matches(r, terms, hits) for r in records))
    return [row for row in rows if included(row)]


def _collect(service, catalog, query):
    work = [_row(r, 'Work', 'work', r['status'])
            for r in _pages(work_product.WorkProduct(service), 'work')]
    builds = {r['id']: _row(r, 'Builds', 'build', r['state'])
              for r in build_product.fold_build_lineage(list(_pages(build_product.BuildProduct(service), 'builds')))}
    _acceptances(service, builds)
    documents, sources, reports = _catalog_snapshot(service, catalog)
    materials = _materials(documents, sources, reports)
    hits = _section_hits(documents, materials, query) if query else {}
    top_materials = _nest(documents, materials, builds)
    rows = work + list(builds.values()) + list(_knowledge(service)) + top_materials
    return rows, hits, sources, reports


def _status(rows, page, reports, sources, repository):
    unavailable = any(row['freshness'] in ('revoked', 'unavailable') for row in rows)
    if unavailable or _unavailable(reports, sources, repository):
        return 'source_unavailable'
    return 'ok' if page else 'empty'


def search(service, catalog, query='', repository='', state='', type='', offset=0,
           limit=None, selected=''):
    """Search all scoped pages, then filter, rank and page metadata rows.

    Facet counts describe matching parent rows after all applied filters; groups
    partition the returned page by product. Asset matches return their parent.
    """
    query = str(query or '').strip()
    if len(query) > 300:
        raise MaterialError('library.query_too_long')
    offset = _integer(offset, 0, 'offset', 0)
    limit = min(_integer(limit, product_core.DEFAULT_LIMIT, 'limit', 1), product_core.MAX_LIMIT)
    view = dict(q=query, repository=repository, state=state, type=type,
                offset=offset, limit=limit, selected=selected)
    rows, hits, sources, reports = _collect(service, catalog, query)
    terms = re.findall(r'\w+', query.casefold())
    rows = _select(rows, terms, hits, repository, state, type)
    rows.sort(key=lambda row: _rank(row, query.casefold()), reverse=True)
    page = rows[offset:offset + limit]
    for row in page:
        if row['group'] == 'Library' and row['freshness'] == 'fresh':
            row['sections'] = hits.get(row['id'], [])
    status = _status(rows, page, reports, sources, repository)
    actions = dict(ok='Open a result or narrow the filters.', empty='Try another title or clear a filter.',
        source_unavailable='Reconnect or reauthorize the Library source, then refresh search.')
    return dict(rows=page, groups={name: [r['id'] for r in page if r['group'] == name]
                for name in ('Work', 'Builds', 'Library')}, counts=_counts(rows), total=len(rows),
        view_state=view, status=status, next_action=actions[status])
