"""Read-only Markdown catalog over operator-configured, project-scoped sources.

This catalog is not model context, graph authority, or a backlog operation.
Only configured roots are read; HTTP clients supply opaque IDs, never paths.
"""
from __future__ import annotations

import datetime as dt
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import sqlite3
import stat
import subprocess
from urllib.parse import parse_qs

from .corpus import CorpusError, parse_front_matter
from .git_inspection import GIT_BINARY, READ_ONLY_CONFIG, READ_ONLY_ENV
from .storage.runtime import private_text

MAX_BYTES = 512 * 1024
MAX_FILES = 5000
MAX_CATALOG_BYTES = 32 * 1024 * 1024
PAGE_SIZE = 40


class MaterialError(ValueError):
    def __init__(self, code, status=400):
        self.code, self.status = code, status
        super().__init__(code)


def configured_sources(service):
    path = Path(service.state_root) / 'library-sources.json'
    if not path.exists() and not path.is_symlink():
        from .library_source_registry import augment_sources
        return augment_sources(service, [])
    try:
        config = json.loads(private_text(path))
        graph = service.graph
        project = (f'{graph.scope.workspace}/{graph.project}'
                   if hasattr(graph, 'project') else 'local')
        if type(config['version']) is not int or config['version'] != 1 or not isinstance(config['projects'], dict):
            raise ValueError
        sources = config['projects'].get(project, [])
        if not isinstance(sources, list) or len(sources) > 20:
            raise ValueError
        seen = set()
        for source in sources:
            if (not isinstance(source, dict)
                    or not re.fullmatch(r'[a-z0-9-]{1,48}', source.get('id', ''))
                    or source['id'] in seen
                    or not isinstance(source.get('name'), str)
                    or not 1 <= len(source['name']) <= 100
                    or source.get('mode') not in ('tracked', 'folder', 'git_snapshot', 'worktree', 'import')
                    or (source.get('mode') == 'git_snapshot' and
                        (not isinstance(source.get('ref'), str) or not 1 <= len(source['ref']) <= 240
                         or '\0' in source['ref'] or source['ref'].startswith('-')))
                    or not isinstance(source.get('root'), str)
                    or '\0' in source['root']
                    or ('category' in source and source['category'] not in
                        ('Plan', 'Research', 'Review', 'Note', 'Design', 'Document'))
                    or not Path(source['root']).is_absolute()):
                raise ValueError
            seen.add(source['id'])
        from .library_source_registry import augment_sources
        return augment_sources(service, sources)
    except (ValueError, KeyError, TypeError, OSError, RuntimeError) as exc:
        raise MaterialError('library.sources_unavailable', 503) from exc


def _read(root, relative):
    """Walk with directory descriptors: no symlink component can escape a root."""
    parts = PurePosixPath(relative).parts
    if not parts or relative.startswith('/') or any(p in ('.', '..') for p in parts):
        raise MaterialError('library.invalid_source')
    descriptor = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for component in parts[:-1]:
            child = os.open(component, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                            dir_fd=descriptor)
            os.close(descriptor)
            descriptor = child
        fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                     dir_fd=descriptor)
        with os.fdopen(fd, 'rb') as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_BYTES:
                raise MaterialError('library.source_too_large')
            raw = stream.read(MAX_BYTES + 1)
            if len(raw) > MAX_BYTES:
                raise MaterialError('library.source_too_large')
            return raw.decode('utf-8'), info
    finally:
        os.close(descriptor)


def _paths(source):
    root = Path(source['root'])
    if root.is_symlink() or not root.is_dir():
        raise MaterialError('library.source_unavailable')
    if source['mode'] == 'tracked':
        result = subprocess.run(
            [str(GIT_BINARY), '-C', str(root), *READ_ONLY_CONFIG, 'ls-files', '-z', '--', 'corpus', 'docs'],
            capture_output=True, check=True, timeout=10, env=READ_ONLY_ENV)
        yield from (name for name in result.stdout.decode().split('\0')
                    if name.endswith('.md'))
    else:
        for directory, dirs, files in os.walk(root, followlinks=False):
            dirs[:] = sorted(d for d in dirs if not d.startswith('.')
                             and not (Path(directory) / d).is_symlink())
            for name in sorted(files):
                if name.endswith('.md') and not name.startswith('.'):
                    yield (Path(directory) / name).relative_to(root).as_posix()


def _material(source, path, text, info):
    try:
        meta, body = parse_front_matter(text)
    except CorpusError:
        meta, body = {}, text
    heading = re.search(r'^#\s+(.+)$', body, re.M)
    title = meta.get('title') or (heading[1] if heading else Path(path).stem.replace('-', ' '))
    category = next((label for part, label in (
        ('plans', 'Plan'), ('research', 'Research'), ('reviews', 'Review'),
        ('notes', 'Note'), ('design', 'Design')) if part in PurePosixPath(path).parts), 'Document')
    if source.get('category') in ('Plan', 'Research', 'Review', 'Note', 'Design', 'Document'):
        category = source['category']
    date = re.search(r'\b(20\d{2}-\d{2}-\d{2})\b', Path(path).name)
    modified = dt.datetime.fromtimestamp(info.st_mtime, dt.timezone.utc).isoformat()
    paragraphs = [p.strip() for p in body.split('\n\n') if p.strip()
                  and not p.lstrip().startswith(('#', '```', '|', '---'))]
    description = re.sub(r'\s+', ' ', paragraphs[0] if paragraphs else '')[:220]
    ident = hashlib.sha256((source['id'] + '\0' + path).encode()).hexdigest()[:32]
    return dict(id=ident, title=title[:240], category=category,
                source_key=hashlib.sha256(str(Path(source['root']).resolve()).encode()).hexdigest(),
                source_id=source['id'], source_name=source['name'], path=path,
                description=description, date=date[1] if date else modified[:10],
                date_label='Document date' if date else 'Modified', modified_at=modified,
                digest=hashlib.sha256(text.encode()).hexdigest(), text=body,
                raw=text, bytes=info.st_size, local=source['mode'] == 'folder')


class MaterialsCatalog:
    def __init__(self, sources, graph=None, blobs=None):
        self.sources = sources
        from .library_archive import LibraryArchive
        self.archive = LibraryArchive(graph, sources, blobs) if graph is not None else None

    def scan_live(self):
        from .library_source_adapters import scan_source
        documents, coverage = [], []
        total_bytes = 0
        for source in self.sources:
            docs, report = scan_source(source)
            accepted = []
            for doc in docs:
                text_bytes=len(doc.get('raw','').encode('utf-8'))
                if len(documents) + len(accepted) >= MAX_FILES or total_bytes + text_bytes > MAX_CATALOG_BYTES:
                    report['error'] = 'Catalog size limit reached; some material is not shown.'
                    report['skipped'] = report.get('skipped', 0) + len(docs) - len(accepted)
                    break
                accepted.append(doc)
                total_bytes += text_bytes
            report['count'] = len(accepted)
            documents.extend(accepted)
            coverage.append(report)
        return documents, coverage

    def scan(self):
        docs, coverage = self.scan_live()
        merged=self.archive.merge(docs) if self.archive else docs
        incomplete={s['id'] for s in coverage if s.get('remaining') or 'Catalog size limit' in (s.get('error') or '')}
        merged=[{**d,'original_status':'not_checked'} if d.get('original_status')=='unavailable' and d['source_id'] in incomplete else d for d in merged]
        referenced={r['id'] for d in merged for r in d.get('candidate_sources',[])}
        merged=[self.observe(d) if d['id'] in referenced and d.get('original_status')=='not_checked' else d for d in merged]
        from .library_candidates import freshness
        merged=[{**d,'candidate_freshness':freshness(d,merged)} if d.get('candidate_sources') else d for d in merged]
        for source in coverage:
            source['visible_count']=sum(d['source_id']==source['id'] for d in merged)
            source['retained_count']=sum(d['source_id']==source['id'] and d.get('retained',False) for d in merged)
            source['unsupported']=sum(d['source_id']==source['id'] and d.get('extraction_status','complete')!='complete' for d in merged)
        return merged, coverage

    def observe(self, document):
        """Check one retained path beyond the current catalog page without claiming it disappeared."""
        from .library_source_adapters import entries, read_file, git, document_from_bytes
        source=next(s for s in self.sources if s['id']==document['source_id'])
        try:
            if source['mode'] in ('tracked','worktree','git_snapshot'):
                entry=next((e for e in entries(source) if e[0]==document['path']),None)
                if entry is None:return {**document,'original_status':'unavailable'}
                path,oid,commit=entry
                if commit:
                    from .library_source_adapters import MAX_ORIGINAL_BYTES
                    if oid is None or int(git(source['root'],'cat-file','-s',oid))>MAX_ORIGINAL_BYTES:
                        raise MaterialError('library.source_unavailable')
                    body,modified=git(source['root'],'cat-file','blob',oid),source.get('observed_at',0)
                else:body,modified=read_file(source['root'],path)
            else:
                commit=None;body,modified=read_file(source['root'],document['path'])
            current=document_from_bytes(source,document['path'],body,modified=modified,commit=commit)
            return {**current,'id':document['id'],'retained':current['digest']==document['digest'],
                'original_status':'available'}
        except (MaterialError,OSError,ValueError,subprocess.SubprocessError):
            return {**document,'original_status':'unavailable'}

    def list(self, *, query='', category='', source='', offset='0', review_store=None, to_review=False, state='', work='', collection=''):
        if len(query) > 300:
            raise MaterialError('library.query_too_long')
        try:
            offset = int(offset)
            if not 0 <= offset:
                raise ValueError
        except (ValueError, TypeError) as exc:
            raise MaterialError('library.offset_invalid') from exc
        docs, coverage = self.scan()
        saved_collections = []
        if self.archive:
            from .library_organization import organize, collections
            docs = organize(self, docs)
            saved_collections = collections(self)
        if collection:
            chosen = next((c for c in saved_collections if c['id'] == collection), None)
            members = {(m['id'], m['source_key']) for m in chosen['members']} if chosen else set()
            docs = [d for d in docs if (d['id'], d['source_key']) in members]
        if review_store is not None:
            reviews = review_store.summaries()
            docs = [{**d, 'review': review_store.state(d, reviews.get(d['id'], []))} for d in docs]
            if to_review:
                docs = [d for d in docs if d['review']['needs_review']]
            if state:
                docs = [d for d in docs if (d['review']['status'] in ('source_changed','evidence_changed','evidence_unavailable')
                    if state == 'needs_recheck' else d['review']['status'] == state)]
        if work:
            if work not in ('prepared','linked','promoted','unlinked'): raise MaterialError('library.filter_invalid')
            docs = [d for d in docs if (not d.get('linked') if work == 'unlinked' else d.get(work))]
        docs = [d for d in docs if (not category or d['category'] == category)
                and (not source or d['source_id'] == source)]
        if query.strip():
            terms = re.findall(r'\w+', query, re.UNICODE)
            with closing(sqlite3.connect(':memory:')) as db:
                db.execute('CREATE VIRTUAL TABLE material USING fts5(id UNINDEXED,title,body,decisions)')
                db.executemany('INSERT INTO material VALUES (?,?,?,?)',
                               [(d['id'], d['title'], d['text'] if d.get('candidate_sources') else d['raw'], d.get('saved_text','')) for d in docs])
                expression = ' AND '.join('"' + t.replace('"', '""') + '"' for t in terms)
                hits = list(db.execute(
                    "SELECT id,snippet(material,-1,'','',' … ',28) FROM material "
                    'WHERE material MATCH ? ORDER BY bm25(material,0,3,1,2),id',
                    (expression,))) if expression else []
            by_id = {d['id']: d for d in docs}
            docs = [{**by_id[ident], 'description': snippet} for ident, snippet in hits]
        else:
            docs.sort(key=lambda d: (d['date'], d['title']), reverse=True)
        page = [{k: v for k, v in d.items() if k not in ('text', 'raw', 'original_bytes', 'original_ref','saved_text','candidate_sources','candidate_freshness','candidate_note')}
                for d in docs[offset:offset + PAGE_SIZE]]
        return dict(materials=page, sources=coverage, collections=saved_collections, total=len(docs),
                    next_offset=offset + len(page) if offset + len(page) < len(docs) else None)

    def get(self, ident, digest):
        if not re.fullmatch(r'[0-9a-f]{32}', ident) or not digest:
            raise MaterialError('library.invalid_reference')
        # Re-enumeration rechecks both configured membership and file content.
        docs, _ = self.scan()
        resolved = {ident}
        if self.archive:
            resolved.update(value for (_, _, alias), value in self.archive.aliases().items() if alias == ident)
        document = (next((d for d in docs if d['id'] == ident and d['digest'] == digest), None)
                    or next((d for d in docs if d['id'] in resolved and d['digest'] == digest), None)
                    or next((d for d in docs if d['id'] == ident), None)
                    or next((d for d in docs if d['id'] in resolved), None))
        if document is None or document['digest'] != digest:
            retained = self.archive.get(ident, digest) if self.archive else None
            if retained is not None:
                retained['original_status'] = ('changed' if document and document.get('original_status') != 'unavailable'
                                               else 'unavailable')
                return retained
        if document and document.get('original_status')=='not_checked':
            current=self.observe(document)
            if current['digest']==digest:return current
            if document['digest']==digest:return {**document,'original_status':'changed'}
            raise MaterialError('library.source_changed',409)
        if document is None:
            raise MaterialError('library.source_unavailable', 404)
        if document['digest'] != digest:
            raise MaterialError('library.source_changed', 409)
        return document

    def refresh(self, document):
        docs, _ = self.scan()
        current = next((d for d in docs if d['id'] == document['id']
                        and d['source_key'] == document['source_key']), None)
        if current is None:
            raise MaterialError('library.source_unavailable', 404)
        if current.get('original_status')=='not_checked':current=self.observe(current)
        return current


def get_materials(request, service, parsed, match):
    from .library_reviews import ReviewStore
    from .server import _route_deps
    query = parse_qs(parsed.query, keep_blank_values=True)
    value = lambda key: (query.get(key) or [''])[0]
    try:
        from .library_source_http import catalog_for
        catalog = catalog_for(service)
        ident = match.group(1) if match is not None else None
        if ident:
            document = catalog.get(ident, value('digest'))
            document['original_available']=not document.get('snapshot_only',False)
            if value('raw') == '1':
                if document.get('reviewable') is False:
                    raise MaterialError('library.text_extraction_incomplete',409)
                original=document.get('original_bytes')
                if original is None and document.get('retained'):
                    original=catalog.archive.original(ident,value('digest'))
                return request._send_text(original.decode('utf-8') if original is not None else document['raw'], 'text/plain; charset=utf-8')
            return request._send_json({k: v for k, v in document.items()
                                       if k not in ('raw', 'original_bytes', 'original_ref')})
        request._send_json(catalog.list(query=value('q'), category=value('category'),
                                        source=value('source'), offset=value('offset') or '0',
                                        state=value('state'), work=value('work'), collection=value('collection'),
                                        review_store=ReviewStore(service.graph,service=service,
                                            canonical=_route_deps(request).canonical_repo_root),
                                        to_review=value('review') == '1'))
    except MaterialError as exc:
        request._send_json({'error': exc.code}, status=exc.status)
