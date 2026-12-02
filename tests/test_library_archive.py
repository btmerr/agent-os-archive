"""Retained sources remain scoped, immutable and usable across file changes."""
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from agentos.library_archive import LibraryArchive, KIND
from agentos.library_materials import MaterialError, _material
from agentos.library_materials import MaterialsCatalog
from agentos.library_reviews import ReviewStore
from agentos.storage.blobs import BlobStore
from agentos.storage.node_reads import iter_select
from tests.native_case import NativeCase


class LibraryArchiveTest(NativeCase):
    def setUp(self):
        super().setUp()
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.source = dict(id='plans', name='Plans', root=str(self.root), mode='folder')
        self.blobs = BlobStore(self.root / 'blobs')
        self.archive = LibraryArchive(self.graph, [self.source], self.blobs)
        self.actor = str(self.scope.principal)

    def document(self, path='plan.md', text='# Plan\n\nUseful work.'):
        return _material(self.source, path, text, SimpleNamespace(st_mtime=100, st_size=len(text.encode())))

    def capture(self, docs):
        return self.archive.capture(docs, actor=self.actor, owner=True)

    def test_retained_versions_rename_copies_and_original_bytes(self):
        old = self.document()
        first = self.capture([old])
        renamed = self.document('moved.md')
        copy = self.document('copy.md')
        self.assertEqual(self.capture([renamed, copy])['captured'], 0)
        self.assertEqual(self.archive.merge([renamed, copy])[0]['id'], old['id'])
        self.assertEqual(len(self.archive.merge([renamed, copy])), 1)
        self.assertEqual(self.archive.get(copy['id'], old['digest'])['id'], old['id'])
        newer = self.document('moved.md', '# Plan\n\nChanged work.')
        self.capture([newer])
        self.assertEqual(len(self.archive.history(old['id'])), 2)
        self.assertEqual(self.archive.get(old['id'], old['digest'])['raw'], old['raw'])
        self.assertEqual(self.archive.merge([])[0]['original_status'], 'unavailable')
        binary = self.document('image.png', '')
        binary['original_bytes'] = b'\x89PNG\x00exact-original'
        binary['format'] = 'image'
        self.capture([binary])
        self.assertEqual(self.archive.original(binary['id'], binary['digest']), binary['original_bytes'])
        self.assertEqual(first['captured'], 1)

    def test_live_changed_version_is_not_claimed_retained_before_capture(self):
        original = self.document(text='# Original A')
        changed = self.document(text='# Live B')
        self.capture([original])
        live = self.archive.merge([changed])[0]
        self.assertFalse(live['retained'])
        self.assertNotIn('captured_at', live)
        self.assertEqual(self.archive.get(original['id'], original['digest'])['raw'], original['raw'])
        self.capture([changed])
        live = self.archive.merge([changed])[0]
        self.assertTrue(live['retained'])
        stored = self.archive.get(changed['id'], changed['digest'])
        self.assertEqual(live['captured_at'], stored['captured_at'])
        self.assertEqual(live['version_id'], stored['version_id'])
        # An earlier exact version remains retained when the live file is restored.
        restored = self.archive.merge([original])[0]
        self.assertTrue(restored['retained'])
        self.assertEqual(restored['captured_at'], self.archive.get(original['id'], original['digest'])['captured_at'])

    def test_migrated_snapshot_does_not_claim_live_original_is_retained(self):
        doc = self.document()
        self.capture([{**doc, 'snapshot_only':True, 'review_saved_at':'2026-01-01T00:00:00Z'}])
        live = self.archive.merge([doc])[0]
        self.assertFalse(live['retained'])
        self.assertNotIn('captured_at', live)
        self.assertTrue(self.archive.get(doc['id'], doc['digest'])['snapshot_only'])

    def test_divergent_live_alias_and_old_bookmark_survive_split(self):
        first_path, second_path = self.root/'first.md', self.root/'second.md'
        original = '# Shared original\n'
        first_path.write_text(original); second_path.write_text(original)
        catalog = MaterialsCatalog([self.source], self.graph, self.blobs)
        initial = {d['path']:d for d in catalog.scan_live()[0]}
        self.capture(list(initial.values()))
        first, second = initial['first.md'], initial['second.md']
        self.assertEqual(self.archive.aliases()[(second['source_key'],second['source_id'],second['id'])], first['id'])
        second_path.write_text('# Changed second file\n')
        changed = next(d for d in catalog.scan_live()[0] if d['path']=='second.md')
        visible = catalog.scan()[0]
        self.assertEqual({d['id'] for d in visible}, {first['id'], second['id']})
        self.assertEqual(catalog.get(second['id'], changed['digest'])['raw'], changed['raw'])
        self.assertEqual(catalog.get(second['id'], second['digest'])['raw'], original)
        self.capture(catalog.scan_live()[0])
        second_path.unlink(); first_path.unlink()
        self.assertEqual(catalog.get(second['id'], changed['digest'])['raw'], changed['raw'])
        self.assertEqual(catalog.get(second['id'], second['digest'])['raw'], original)
        self.assertEqual({r['digest'] for r in self.archive.history(second['id'])},
                         {second['digest'], changed['digest']})
        revoked = LibraryArchive(self.graph, [{**self.source,'root':str(self.root/'other')}], self.blobs)
        self.assertIsNone(revoked.get(second['id'], second['digest']))
        self.assertEqual(revoked.history(second['id']), [])

    def test_current_grant_and_membership_gate_retained_read_and_capture(self):
        doc = self.document()
        self.capture([doc])
        self.assertIsNone(LibraryArchive(self.graph, [], self.blobs).get(doc['id'], doc['digest']))
        changed = {**self.source, 'root': str(self.root / 'other')}
        self.assertIsNone(LibraryArchive(self.graph, [changed], self.blobs).get(doc['id'], doc['digest']))
        with self.assertRaisesRegex(MaterialError, 'owner_required'):
            self.archive.capture([doc], actor='spoofed', owner=True)
        import psycopg
        with self.assertRaises((MaterialError, psycopg.errors.InsufficientPrivilege)):
            LibraryArchive(self.reader_graph(), [self.source], self.blobs).capture(
                [doc], actor=str(self.reader), owner=True)
        self.assertEqual(len(list(iter_select(self.graph, 'Evidence', payload={'kind': KIND}))), 1)

    def test_independently_reviewed_copies_are_not_collapsed(self):
        first, second = self.document(), self.document('second.md')
        for doc in (first, second):
            self.graph.put_node('Evidence', dict(kind='library.review', material_id=doc['id']), {'creator': self.actor})
        self.capture([first, second])
        self.assertEqual(len(self.archive.merge([first, second])), 2)
        renamed = self.document('third.md')
        self.capture([renamed])
        self.assertEqual(len(self.archive.merge([renamed])), 3)

    def test_read_only_lookup_and_repeated_capture_do_not_write(self):
        doc = self.document()
        self.capture([doc])
        before = len(self.graph.nodes_of_type('Evidence'))
        self.archive.get(doc['id'], doc['digest'])
        self.archive.history(doc['id'])
        self.archive.merge([])
        self.assertEqual(self.capture([doc])['unchanged'], 1)
        self.assertEqual(len(self.graph.nodes_of_type('Evidence')), before)

    def test_many_material_recapture_reads_history_once_without_writes(self):
        from unittest.mock import patch
        documents = [self.document(f'plan-{index}.md', f'# Plan {index}\n\nUnique scope {index}.')
                     for index in range(64)]
        self.assertEqual(self.capture(documents)['captured'], 64)
        before = len(self.graph.nodes_of_type('Evidence'))
        with patch.object(self.archive, 'records', wraps=self.archive.records) as reads:
            result = self.capture(documents)
        self.assertEqual(result['captured'], 0)
        self.assertEqual(result['unchanged'], 64)
        self.assertEqual(len(self.graph.nodes_of_type('Evidence')), before)
        self.assertEqual(sum(not call.args or call.args == (KIND,) for call in reads.call_args_list), 1)

    def test_catalog_rename_and_deletion_keep_review_entry_usable(self):
        from uuid import uuid4
        path = self.root / 'plan.md'
        path.write_text('# Plan\n\nUseful work.')
        catalog = MaterialsCatalog([self.source], self.graph, self.blobs)
        doc = catalog.scan_live()[0][0]
        review = ReviewStore(self.graph).save(doc, dict(request_id=str(uuid4()),
            source_key=doc['source_key'], source_digest=doc['digest'], scope_id='document',
            base_review_id=None, disposition='worth_pursuing', note='Useful.', links=[]),
            actor=self.actor, owner=True)['review']
        self.capture([doc])
        path.rename(self.root / 'renamed.md')
        self.capture(catalog.scan_live()[0])
        current = catalog.get(doc['id'], doc['digest'])
        self.assertEqual(current['path'], 'renamed.md')
        (self.root / 'renamed.md').unlink()
        retained = catalog.get(doc['id'], doc['digest'])
        self.assertEqual(retained['original_status'], 'unavailable')
        self.assertEqual(ReviewStore(self.graph).latest(retained['id'], 'document').id, review['id'])
        self.assertEqual(catalog.refresh(retained)['digest'], doc['digest'])

    def test_review_migration_discloses_snapshot_limits(self):
        from uuid import uuid4
        doc = self.document()
        ReviewStore(self.graph).save(doc, dict(request_id=str(uuid4()),
            source_key=doc['source_key'], source_digest=doc['digest'], scope_id='document',
            base_review_id=None, disposition='worth_pursuing', note='Useful.', links=[]),
            actor=self.actor, owner=True)
        result = self.archive.migrate_reviews(actor=self.actor, owner=True)
        self.assertEqual(result['captured'], 1)
        self.assertTrue(self.archive.get(doc['id'], doc['digest'])['snapshot_only'])
        with self.assertRaisesRegex(MaterialError, 'original_not_retained'):
            self.archive.original(doc['id'], doc['digest'])
        self.capture([doc])
        self.assertFalse(self.archive.get(doc['id'], doc['digest']).get('snapshot_only', False))
        self.assertEqual(self.archive.original(doc['id'], doc['digest']), doc['raw'].encode())

    def test_restored_version_is_latest_and_divergent_copy_splits(self):
        first = self.document()
        second = self.document(text='# Plan\n\nChanged.')
        self.capture([first])
        self.capture([second])
        self.capture([first])
        self.assertEqual(self.archive.merge([])[0]['digest'], first['digest'])
        copy = self.document('copy.md')
        self.capture([first, copy])
        self.assertEqual(len(self.archive.merge([first, copy])), 1)
        changed = self.document('copy.md', '# Separate work')
        self.capture([first, changed])
        self.assertEqual(len(self.archive.merge([first, changed])), 2)
        self.assertEqual(self.archive.get(changed['id'], changed['digest'])['id'], changed['id'])

    def test_old_review_migration_cannot_replace_latest_original(self):
        from uuid import uuid4
        first = self.document(text='# Old plan\n\nFirst scope.')
        ReviewStore(self.graph).save(first, dict(request_id=str(uuid4()),
            source_key=first['source_key'], source_digest=first['digest'], scope_id='document',
            base_review_id=None, disposition='worth_pursuing', note='Earlier assessment.', links=[]),
            actor=self.actor, owner=True)
        latest = self.document(text='# Current plan\n\nSecond scope.')
        self.capture([latest])
        captured = self.archive.latest()[latest['id']]
        self.archive.migrate_reviews(actor=self.actor, owner=True)
        self.assertEqual(self.graph.head_of(captured.id).id, captured.id)
        retained = self.archive.merge([])[0]
        self.assertEqual(retained['digest'], latest['digest'])
        self.assertEqual(retained['raw'], latest['raw'])
        historical = self.archive.get(first['id'], first['digest'])
        self.assertTrue(historical['snapshot_only'])
        self.assertFalse(historical['reviewable'])
        self.assertEqual({v['digest'] for v in self.archive.history(first['id'])},
                         {first['digest'], latest['digest']})

    def test_snapshot_review_time_and_exact_original_precede_migration_order(self):
        older = {**self.document(text='# Older review'), 'snapshot_only':True,
                 'review_saved_at':'2026-01-01T00:00:00Z'}
        newer = {**self.document(text='# Newer review'), 'snapshot_only':True,
                 'review_saved_at':'2026-02-01T00:00:00Z'}
        self.capture([newer])
        self.capture([older])
        self.assertEqual(self.archive.merge([])[0]['digest'], newer['digest'])
        original = self.document(text='# Exact original')
        self.capture([original])
        # Simulate an already-persisted later migration sharing the legacy digest.
        node = next(n for n in self.archive.records() if n.payload['source_digest']==original['digest'])
        payload = {**node.payload, 'document':{**node.payload['document'], 'snapshot_only':True,
                                              'review_saved_at':'2026-03-01T00:00:00Z'}}
        self.graph.put_node('Evidence', payload, {'creator':self.actor})
        self.assertFalse(self.archive.get(original['id'], original['digest']).get('snapshot_only', False))
        self.assertEqual(self.archive.original(original['id'], original['digest']), original['raw'].encode())
