"""Bounded source capture with durable continuation and retry receipts."""
from uuid import UUID

from .ids import content_digest, utc_now
from .library_materials import MaterialError
from .library_source_adapters import scan_source
from .library_source_registry import owner
from .storage.node_reads import iter_select

KIND = 'library.capture_page'


def observations(catalog):
    result = {}
    signatures = {s['id']: content_digest(s) for s in catalog.sources}
    for node in iter_select(catalog.archive.graph, 'Evidence', payload={'kind': KIND}, insertion_order=True):
        for report in node.payload['sources']:
            if signatures.get(report['id']) == report['signature']:
                result.setdefault(report['id'], report)
    return result


def capture_page(service, catalog, body):
    if not isinstance(body, dict) or set(body) - {'request_id'}:
        raise MaterialError('library.source_fields_invalid')
    request_id = body.get('request_id')
    if request_id is not None:
        try: request_id = str(UUID(request_id))
        except (ValueError, TypeError, AttributeError) as exc:
            raise MaterialError('library.request_id_invalid') from exc
    graph = service.graph
    with graph.lock, graph.transaction():
        actor = owner(graph)
        if request_id:
            prior = next(iter_select(graph, 'Evidence', payload=dict(kind=KIND, request_id=request_id, actor=actor)), None)
            if prior:
                signatures={s['id']:content_digest(s) for s in catalog.sources}
                if any(signatures.get(s['id'])!=s['signature'] for s in prior.payload['sources']):
                    raise MaterialError('library.capture_sources_changed',409)
                return prior.payload['result']
        previous = observations(catalog)
        continuing = any(s.get('remaining') or s.get('unavailable') for s in previous.values())
        reports, captured, unchanged, materials = [], 0, 0, []
        for source in catalog.sources:
            old = previous.get(source['id'], {}) if continuing else {}
            if old and not old.get('remaining') and not old.get('unavailable'):
                reports.append(old)
                continue
            docs, report = scan_source(source, after=old.get('next_after') or '')
            result = catalog.archive.capture(docs, actor=actor, owner=True)
            captured += result['captured']; unchanged += result['unchanged']; materials.extend(result['materials'])
            unavailable = bool(report['error'] and 'unavailable' in report['error'])
            reports.append({**report, 'signature': content_digest(source), 'observed_at': utc_now(),
                'unavailable': unavailable, 'next_after': old.get('next_after') if unavailable else report['next_after'],
                'examined_total': old.get('examined_total', 0) + (report['examined'] if not unavailable else 0),
                'captured_total': old.get('captured_total', 0) + result['captured'],
                'excluded_total': old.get('excluded_total', 0) + report['skipped'],
                'last_complete_at': (old.get('last_complete_at') or previous.get(source['id'], {}).get('last_complete_at'))
                    if report['remaining'] or unavailable else utc_now()})
        migration = catalog.archive.migrate_reviews(actor=actor, owner=True)
        result = dict(captured=captured, unchanged=unchanged, materials=materials, sources=reports,
            migration=migration, remaining=sum(s['remaining'] for s in reports),
            complete=not any(s['remaining'] or s['unavailable'] for s in reports))
        graph.put_node('Evidence', dict(kind=KIND, request_id=request_id, actor=actor,
            sources=reports, result=result, observed_at=utc_now()), {'creator': actor})
        return result
