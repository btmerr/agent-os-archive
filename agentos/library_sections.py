"""Search, read, and attach exact Library sections with visible provenance.

Sections come only from the project's authorized Library catalog, so access is
identical to a Library material read. Splitting and metadata reuse the corpus
index rules. Attaching records the exact section digest on existing Work and
never changes or starts that Work. Nothing here injects text into prompts.
"""
import datetime as dt
import hashlib
import re
import sqlite3
from contextlib import closing
from uuid import UUID

from .corpus import (CorpusError, _bounded_sections, _dated_research_fetched, _infer_kind, _infer_status,
                     _reverify_days, parse_front_matter)
from .ids import content_digest, utc_now
from .library_materials import MaterialError
from .storage.node_reads import iter_select

KIND = 'library.section_attachment'
PAGE_SIZE = 40
INCLUDE = ('', 'superseded', 'all')


def _document_sections(doc, superseded_paths):
    try:
        meta, body = parse_front_matter(doc['raw'])
        kind = _infer_kind(doc['path'], meta)
        status = _infer_status(doc['path'], kind, meta)
        reverify = _reverify_days(doc['path'], meta.get('source', 'repo'), meta)
        verified = True
    except CorpusError:
        meta, body, kind, status, reverify, verified = {}, doc['text'], 'research', 'current', None, False
    fetched = meta.get('fetched') or _dated_research_fetched(doc['path'])
    due = None
    if fetched and reverify:
        try:
            due = (dt.date.fromisoformat(fetched) + dt.timedelta(days=reverify)).isoformat()
        except ValueError:
            due = None
    superseded = status == 'superseded' or doc['path'] in superseded_paths
    seen = {}
    for heading, text in _bounded_sections(body):
        occurrence = seen[heading] = seen.get(heading, -1) + 1
        ident = hashlib.sha256('\0'.join((doc['id'], doc['source_key'], heading, str(occurrence))).encode()).hexdigest()[:32]
        yield dict(id=ident, material_id=doc['id'], material_digest=doc['digest'], title=doc['title'],
            heading=heading or doc['title'], path=doc['path'], source_id=doc['source_id'],
            source_name=doc['source_name'], kind=kind, corpus_status=status, superseded=superseded,
            verified=verified, modified_at=doc.get('modified_at'), fetched=fetched, reverify_due=due,
            reverify_overdue=bool(due and due < dt.date.today().isoformat()),
            digest='sha256:' + hashlib.sha256(text.encode('utf-8')).hexdigest(), text=text)


def all_sections(catalog):
    docs, _ = catalog.scan()
    docs = [d for d in docs if d.get('path', '').endswith('.md') and d.get('raw') is not None
            and not d.get('candidate_sources') and d.get('reviewable', True)
            and d.get('original_status') != 'unavailable']
    superseded = set()
    for doc in docs:
        try:
            meta, _ = parse_front_matter(doc['raw'])
        except CorpusError:
            continue
        superseded.update(p.strip() for p in meta.get('supersedes', '').split(',') if p.strip())
    return [section for doc in docs for section in _document_sections(doc, superseded)]


def search(catalog, *, query='', include='', offset='0'):
    if len(query) > 300:
        raise MaterialError('library.query_too_long')
    if include not in INCLUDE:
        raise MaterialError('library.filter_invalid')
    try:
        offset = int(offset or 0)
        if offset < 0:
            raise ValueError
    except (TypeError, ValueError) as exc:
        raise MaterialError('library.offset_invalid') from exc
    sections = all_sections(catalog)
    hidden = sum(1 for s in sections if s['superseded'] or not s['verified'])
    if include == '':
        sections = [s for s in sections if not s['superseded'] and s['verified']]
    elif include == 'superseded':
        sections = [s for s in sections if s['superseded'] or not s['verified']]
    terms = re.findall(r'\w+', query, re.UNICODE)
    excerpts = {}
    if terms:
        with closing(sqlite3.connect(':memory:')) as db:
            db.execute('CREATE VIRTUAL TABLE section USING fts5(id UNINDEXED,heading,path,body)')
            db.executemany('INSERT INTO section VALUES (?,?,?,?)', [(s['id'], s['heading'], s['path'], s['text']) for s in sections])
            expression = ' AND '.join('"' + t.replace('"', '""') + '"' for t in terms)
            rows = list(db.execute("SELECT id,snippet(section,3,'','',' … ',28) FROM section WHERE section MATCH ? "
                                   'ORDER BY bm25(section,0,4,2,1),id', (expression,)))
        by_id = {s['id']: s for s in sections}
        sections = [by_id[ident] for ident, _ in rows]
        excerpts = dict(rows)
    else:
        sections.sort(key=lambda s: (s['modified_at'] or '', s['path']), reverse=True)
    page = [{**{k: v for k, v in s.items() if k != 'text'}, 'excerpt': excerpts.get(s['id']) or s['text'][:280]}
            for s in sections[offset:offset + PAGE_SIZE]]
    return dict(sections=page, total=len(sections), hidden_by_default=hidden,
                next_offset=offset + len(page) if offset + len(page) < len(sections) else None)


def read(catalog, ident):
    if not re.fullmatch(r'[0-9a-f]{32}', ident or ''):
        raise MaterialError('library.invalid_reference')
    section = next((s for s in all_sections(catalog) if s['id'] == ident), None)
    if section is None:
        raise MaterialError('library.section_unavailable', 404)
    return section


def attach(service, catalog, body, actor):
    from .library_comparison import record
    if (set(body) - {'note'} != {'request_id', 'section_id', 'digest', 'target'}
            or any(not isinstance(v, str) for v in body.values()) or len(body.get('note', '')) > 2000):
        raise MaterialError('library.section_fields_invalid')
    try:
        UUID(body['request_id'])
    except ValueError as exc:
        raise MaterialError('library.request_id_invalid') from exc
    graph = service.graph
    request_digest = content_digest(body)
    with graph.transaction():
        prior = next(iter_select(graph, 'Evidence', payload=dict(kind=KIND, request_id=body['request_id'], attached_by=actor)), None)
        if prior:
            if prior.payload['request_digest'] != request_digest:
                raise MaterialError('library.request_conflict', 409)
            return dict(attachment_id=prior.id, already_attached=True)
        section = read(catalog, body['section_id'])
        if section['digest'] != body['digest']:
            raise MaterialError('library.section_changed', 409)
        target = record(graph, body['target'])
        key = content_digest([target['id'], section['id'], section['digest']])
        existing = next(iter_select(graph, 'Evidence', payload=dict(kind=KIND, attachment_key=key)), None)
        if existing:
            return dict(attachment_id=existing.id, already_attached=True)
        node = graph.put_node('Evidence', dict(kind=KIND, target_id=target['id'], target_digest=target['digest'],
            section_id=section['id'], section_digest=section['digest'], material_id=section['material_id'],
            material_digest=section['material_digest'], source_id=section['source_id'], path=section['path'],
            heading=section['heading'], text=section['text'], note=body.get('note', '').strip(),
            attachment_key=key, request_id=body['request_id'], request_digest=request_digest,
            attached_by=actor, saved_at=utc_now()), {'creator': actor})
        graph.put_edge(target['id'], node.id, 'derived_from')
        return dict(attachment_id=node.id, already_attached=False)


def attached(service, catalog, head):
    """Attached section copies for one Work head, each checked against the current section."""
    graph = service.graph
    rows = [n for n in iter_select(graph, 'Evidence', payload={'kind': KIND}, insertion_order=True)
            if graph.head_of(n.payload['target_id']).id == head]
    if not rows:
        return []
    current = {s['id']: s for s in all_sections(catalog)}
    result = []
    for node in rows:
        p = node.payload
        now = current.get(p['section_id'])
        status = 'unavailable' if now is None else 'current' if now['digest'] == p['section_digest'] else 'changed'
        result.append(dict(id=node.id, kind='section', title=p['heading'], path=p['path'], note=p.get('note', ''),
            section_id=p['section_id'], digest=p['section_digest'], current_digest=now and now['digest'],
            status=status, attached_text=p['text'], attached_at=p['saved_at'], same_project=True,
            href='/work#/library?view=sections&section=' + p['section_id']))
    return result
