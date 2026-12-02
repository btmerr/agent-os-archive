"""Immutable, project-scoped Library versions and source aliases.

Only explicit capture writes. Current configured grants gate every retained read.
"""
from __future__ import annotations

import hashlib
from datetime import datetime, timezone
from pathlib import Path

from .ids import utc_now
from .library_materials import MaterialError
from .storage.node_reads import iter_select

KIND = 'library.material_version'
ALIAS = 'library.material_alias'


def _preferred(node, previous):
    """Exact captures use publication order; recovered snapshots use review time."""
    if previous is None:
        return True
    document, prior = node.payload['document'], previous.payload['document']
    if bool(document.get('snapshot_only')) != bool(prior.get('snapshot_only')):
        return not document.get('snapshot_only')
    if not document.get('snapshot_only'):
        return False  # records arrive in newest publication order
    def reviewed(doc):
        value = doc.get('review_saved_at') or doc.get('modified_at')
        try:
            parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
            return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
        except (ValueError, TypeError, AttributeError):
            return datetime.min.replace(tzinfo=timezone.utc)
    return reviewed(document) > reviewed(prior)


def source_key(source):
    return hashlib.sha256(str(Path(source['root']).resolve()).encode()).hexdigest()


class LibraryArchive:
    def __init__(self, graph, sources, blobs=None):
        self.graph, self.sources, self.blobs = graph, sources, blobs

    def allowed(self, payload):
        granted=lambda ref:any(s['id'] == ref['source_id'] and source_key(s) == ref['source_key'] for s in self.sources)
        return granted(payload) and all(granted(ref) for ref in payload.get('document',{}).get('candidate_sources',[]))

    def records(self, kind=KIND):
        return [n for n in iter_select(self.graph, 'Evidence', payload={'kind': kind},
                                      insertion_order=True) if self.allowed(n.payload)]

    def aliases(self):
        result = {}
        for node in self.records(ALIAS):
            p = node.payload
            result.setdefault((p['source_key'], p['source_id'], p['alias_id']), p['material_id'])
        return result

    def canonical(self, ident, key, source_id):
        return self.aliases().get((key, source_id, ident), ident)

    def _document(self, node):
        p = node.payload
        doc = dict(p['document'])
        if p.get('body_ref'):
            if self.blobs is None:
                raise MaterialError('library.retained_body_unavailable', 503)
            doc.update(self.blobs.read_json(p['body_ref']))
        doc.update(retained=True, captured_at=p['captured_at'], version_id=node.id)
        return doc

    def latest(self, records=None):
        result = {}
        for node in self.records() if records is None else records:
            ident = node.payload['material_id']
            previous = result.get(ident)
            if _preferred(node, previous):
                result[ident] = node
        return result

    def locations(self, ident):
        return [dict(id=n.payload['alias_id'], path=n.payload['path'])
                for n in self.records(ALIAS) if n.payload['material_id'] == ident]

    def historical_targets(self, ident):
        targets = {}
        for node in self.records(ALIAS):
            p = node.payload
            if p['alias_id'] == ident:
                targets.setdefault((p['source_key'], p['source_id']), set()).add(p['material_id'])
        return targets

    def get(self, ident, digest):
        targets = self.historical_targets(ident)
        selected = None
        for node in self.records():
            p = node.payload
            candidates = {ident} | targets.get((p['source_key'], p['source_id']), set())
            if p['material_id'] in candidates and p['source_digest'] == digest:
                direct = p['material_id'] == ident
                prior_direct = selected is not None and selected.payload['material_id'] == ident
                if selected is None or (direct and not prior_direct) or (direct == prior_direct and _preferred(node, selected)):
                    selected = node
        return ({**self._document(selected), 'aliases': self.locations(selected.payload['material_id'])}
                if selected is not None else None)

    def history(self, ident):
        result = []
        targets = self.historical_targets(ident)
        for node in self.records():
            p = node.payload
            if p['material_id'] not in ({ident} | targets.get((p['source_key'], p['source_id']), set())):
                continue
            result.append(dict(id=p['material_id'], digest=p['source_digest'],
                title=p['document']['title'], path=p['document']['path'],
                captured_at=p['captured_at'], version_id=node.id,
                snapshot_only=bool(p['document'].get('snapshot_only')),
                review_saved_at=p['document'].get('review_saved_at'),
                extraction_status=p['document'].get('extraction_status', 'complete')))
        return result

    def original(self, ident, digest):
        document = self.get(ident, digest)
        if document is None:
            raise MaterialError('library.source_unavailable', 404)
        if document.get('snapshot_only'):
            raise MaterialError('library.original_not_retained', 404)
        ref = document.get('original_ref')
        if ref:
            if self.blobs is None:
                raise MaterialError('library.retained_body_unavailable', 503)
            return self.blobs.read(ref)
        return document['raw'].encode('utf-8')

    def migrate_reviews(self, *, actor, owner):
        """Recover truthful review snapshots; never label them original file bytes."""
        known = {(n.payload['material_id'], n.payload['source_digest']) for n in self.records()}
        documents, sections = [], 0
        for node in iter_select(self.graph, 'Evidence', payload={'kind': 'library.review'}, insertion_order=True):
            p = node.payload
            if not self.allowed(p) or (p['material_id'], p['source_digest']) in known:
                continue
            if p['scope_id'] != 'document':
                sections += 1
                continue
            raw = p['source_snapshot']
            source = next(s for s in self.sources if s['id'] == p['source_id'])
            documents.append(dict(id=p['material_id'], source_id=p['source_id'], source_key=p['source_key'],
                source_name=source['name'], title=p['source_title'], path=p['source_path'],
                digest=p['source_digest'], raw=raw, text=raw, bytes=len(raw.encode()),
                category='Document', description='Retained whole-document review snapshot.',
                date=p['saved_at'][:10], date_label='Reviewed', modified_at=p['saved_at'], review_saved_at=p['saved_at'],
                local=True, snapshot_only=True, reviewable=False, extraction_status='partial',
                extraction_note='Recovered review text. Original file bytes and front matter may not be retained.'))
            known.add((p['material_id'], p['source_digest']))
        result = self.capture(list(reversed(documents)), actor=actor, owner=owner)
        result['section_snapshots'] = sections
        return result

    def review_snapshots(self, ident):
        return [dict(id=n.id, scope_id=n.payload['scope_id'], scope_title=n.payload['scope_title'],
                     source_digest=n.payload['source_digest'], source_snapshot=n.payload['source_snapshot'],
                     saved_at=n.payload['saved_at'], snapshot_only=True)
                for n in iter_select(self.graph, 'Evidence', payload={'kind': 'library.review', 'material_id': ident},
                                     insertion_order=True) if self.allowed(n.payload)]

    def merge(self, live):
        versions = self.records()
        aliases, latest = self.aliases(), self.latest(versions)
        originals = {}
        for node in versions:
            if not node.payload['document'].get('snapshot_only'):
                originals.setdefault((node.payload['material_id'], node.payload['source_digest']), node)
        result = {}
        live_digests = {}
        for doc in live:
            ident = aliases.get((doc['source_key'], doc['source_id'], doc['id']), doc['id'])
            live_digests.setdefault(ident, set()).add(doc['digest'])
        for doc in live:
            ident = aliases.get((doc['source_key'], doc['source_id'], doc['id']), doc['id'])
            if ident != doc['id'] and len(live_digests[ident]) > 1:
                ident = doc['id']
            captured = originals.get((ident, doc['digest']))
            result.setdefault(ident, {**doc, 'id': ident, 'original_status': 'available',
                'retained': captured is not None,
                **({'captured_at':captured.payload['captured_at'], 'version_id':captured.id}
                   if captured is not None else {})})
        for ident, node in latest.items():
            if ident not in result:
                mode = next(s['mode'] for s in self.sources if s['id'] == node.payload['source_id'])
                result[ident] = {**self._document(node),
                    'original_status': 'retained' if mode in ('import', 'graph') else 'unavailable'}
        return list(result.values())

    def capture(self, documents, *, actor, owner):
        if owner is not True or not actor:
            raise MaterialError('library.capture_owner_required', 403)
        with self.graph.lock, self.graph.transaction() as tx:
            if hasattr(self.graph, 'database'):
                member = tx.conn.execute('SELECT role FROM memberships WHERE workspace_id=%s '
                    'AND project_id=%s AND principal_id=%s',
                    (tx.scope.workspace, tx.project, tx.scope.principal)).fetchone()
                if member is None or member['role'] != 'owner' or actor != str(tx.scope.principal):
                    raise MaterialError('library.capture_owner_required', 403)
            return self._capture(documents, actor)

    def _capture(self, documents, actor):
        versions = self.records()
        aliases, latest = self.aliases(), self.latest(versions)
        known_versions = {}
        for node in versions:
            key = node.payload['material_id'], node.payload['source_digest']
            if _preferred(node, known_versions.get(key)):
                known_versions[key] = node
        captured, unchanged, materials = 0, 0, []
        # Existing review/draft identities must never be collapsed into another material.
        protected = {n.payload.get('material_id') for kind in ('library.review', 'library.idea_draft')
                     for n in iter_select(self.graph, 'Evidence', payload={'kind': kind})}
        for original in sorted(documents, key=lambda d: (d['source_id'], d['path'])):
            if not self.allowed(original):
                raise MaterialError('library.source_unavailable', 404)
            doc = dict(original)
            raw_bytes = doc.pop('original_bytes', None)
            key = (doc['source_key'], doc['source_id'], doc['id'])
            ident = aliases.get(key, doc['id'])
            diverged = (ident != doc['id']
                        and any(other['id'] != doc['id'] and
                            aliases.get((other['source_key'], other['source_id'], other['id']), other['id']) == ident
                            and other['digest'] != doc['digest'] for other in documents))
            if diverged:
                ident = doc['id']
            if ident not in latest and doc['id'] not in protected and not doc.get('candidate_sources'):
                matches = [n for n in latest.values() if n.payload['source_key'] == doc['source_key']
                           and n.payload['source_id'] == doc['source_id']
                           and n.payload['source_digest'] == doc['digest']]
                # Exact copies share identity only inside the same grant. Ambiguous
                # historical duplicates remain independent instead of guessing a rename.
                if len(matches) == 1:
                    ident = matches[0].payload['material_id']
            if key not in aliases or diverged:
                self.graph.put_node('Evidence', dict(kind=ALIAS, material_id=ident,
                    alias_id=doc['id'], source_key=doc['source_key'], source_id=doc['source_id'],
                    path=doc['path'], captured_at=utc_now()), {'creator': actor})
                aliases[key] = ident
            doc['id'] = ident
            prior = latest.get(ident)
            known = known_versions.get((ident, doc['digest']))
            if (doc.get('snapshot_only') and known) or (prior and prior.payload['source_digest'] == doc['digest']
                    and (not prior.payload['document'].get('snapshot_only') or doc.get('snapshot_only'))):
                unchanged += 1
            else:
                if raw_bytes is not None:
                    if self.blobs is None:
                        raise MaterialError('library.retained_body_unavailable', 503)
                    doc['original_ref'] = self.blobs.put(raw_bytes)
                payload = dict(kind=KIND, schema='agentos.library-material.v1',
                    material_id=ident, source_id=doc['source_id'], source_key=doc['source_key'],
                    source_digest=doc['digest'], captured_at=utc_now(), document=doc)
                if self.blobs is not None:
                    payload['body_ref'] = self.blobs.put_json({k: doc.pop(k) for k in ('text', 'raw')})
                node = self.graph.put_node('Evidence', payload, {'creator': actor})
                if prior and not doc.get('snapshot_only'):
                    self.graph.put_edge(node.id, prior.id, 'supersedes')
                latest[ident] = node
                version_key = ident, doc['digest']
                if not doc.get('snapshot_only') or _preferred(node, known_versions.get(version_key)):
                    known_versions[version_key] = node
                captured += 1
            materials.append(dict(id=ident, digest=doc['digest'], path=doc['path']))
        return dict(captured=captured, unchanged=unchanged, materials=materials)
