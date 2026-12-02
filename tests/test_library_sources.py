"""Real disposable files, Git commits and native project-scoped source records."""
import base64
import hashlib
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from uuid import uuid4

from agentos.library_archive import LibraryArchive
from agentos.library_imports import LibraryImports, CHUNK_BYTES
from agentos.library_materials import MaterialError, MaterialsCatalog
from agentos.library_promotion_context import repositories
from agentos.library_source_adapters import MAX_ORIGINAL_BYTES, scan_source
from agentos.library_source_http import capture_record
from agentos.library_source_registry import augment_sources, register_snapshot, revoke_snapshot
from agentos.storage.blobs import BlobStore
from tests.native_case import NativeCase


def git(root, *args):
    return subprocess.check_output(['/usr/bin/git', '-C', str(root), *args], stderr=subprocess.STDOUT).decode().strip()


class LibrarySourceFilesTest(unittest.TestCase):
    def test_format_coverage_originals_limits_and_symlinks(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            fixtures = {'readme.md': b'# Plan', 'notes.txt': b'Plain text',
                        'paper.pdf': b'%PDF-1.7\nFixture', 'photo.png': b'\x89PNG' + b'x' * (1024 * 1024),
                        'active.svg': b'<svg><script>bad()</script></svg>', 'unknown.bin': b'private'}
            for path, body in fixtures.items(): (root / path).write_bytes(body)
            (root / 'linked.txt').symlink_to(root / 'notes.txt')
            with (root / 'huge.png').open('wb') as stream: stream.truncate(MAX_ORIGINAL_BYTES + 1)
            docs, coverage = scan_source(dict(id='files', name='Files', root=directory, mode='folder'))
            by_path = {d['path']: d for d in docs}
            self.assertEqual(set(by_path), set(fixtures) - {'unknown.bin'})
            for path, doc in by_path.items():
                self.assertEqual(doc['original_bytes'], fixtures[path])
                self.assertEqual(doc['digest'], hashlib.sha256(fixtures[path]).hexdigest())
            self.assertTrue(by_path['notes.txt']['reviewable'])
            for path in ('paper.pdf', 'photo.png', 'active.svg'):
                self.assertFalse(by_path[path]['reviewable'])
                self.assertNotEqual(by_path[path]['extraction_status'], 'complete')
            self.assertEqual(coverage['skipped'], 3)
            self.assertEqual(coverage['unsupported'], 3)
            self.assertEqual(coverage['status'], 'partial')

    def test_tracked_formats_exclude_untracked_content(self):
        with TemporaryDirectory() as directory:
            root = Path(directory); git(root, 'init', '-q')
            (root / 'docs').mkdir()
            for name in ('note.txt', 'picture.png', 'report.pdf', 'untracked.txt'):
                (root / 'docs' / name).write_bytes(b'fixture')
            git(root, 'add', 'docs/note.txt', 'docs/picture.png', 'docs/report.pdf')
            docs, _ = scan_source(dict(id='repo', name='Repo', root=directory, mode='tracked'))
            self.assertEqual({d['path'] for d in docs}, {'docs/note.txt', 'docs/picture.png', 'docs/report.pdf'})


class LibrarySourcesNativeTest(NativeCase):
    def setUp(self):
        super().setUp()
        temp = TemporaryDirectory(); self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.repo = self.root / 'repo'; self.repo.mkdir()
        git(self.repo, 'init', '-q')
        (self.repo / 'docs').mkdir(); (self.repo / 'docs/plan.txt').write_text('First committed plan.')
        git(self.repo, 'add', 'docs')
        git(self.repo, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid', 'commit', '-qm', 'initial')
        host = self.identities.host(self.scope.workspace, 'Library source fixture')
        self.identities.bind_checkout(self.scope.workspace, host, str(self.repo), self.project)
        self.service = SimpleNamespace(graph=self.graph, state_root=self.root, registry=SimpleNamespace(host=host))
        self.blobs = BlobStore(self.root / 'blobs')
        self.actor = str(self.scope.principal)

    def sources(self):
        return augment_sources(self.service, [])

    def snapshot_body(self):
        checkout = repositories(self.service, self.graph, lambda p:p)[0]
        return dict(request_id=str(uuid4()), checkout=checkout['id'], ref='HEAD', name='Saved branch')

    def test_pinned_snapshot_retry_and_revocation(self):
        body = self.snapshot_body()
        with self.assertRaisesRegex(MaterialError, 'repository_unavailable'):
            register_snapshot(self.service, lambda p:p, {**body, 'checkout':'unregistered'})
        source = register_snapshot(self.service, lambda p:p, body)
        docs, _ = scan_source(source)
        archive = LibraryArchive(self.graph, self.sources(), self.blobs)
        receipt = archive.capture(docs, actor=self.actor, owner=True)
        count = len(self.graph.nodes_of_type('Evidence'))
        self.assertEqual(register_snapshot(self.service, lambda p:p, body), source)
        self.assertEqual(register_snapshot(self.service, lambda p:p,
            {**body,'request_id':'{'+body['request_id'].upper()+'}'}), source)
        self.assertEqual(archive.capture(docs, actor=self.actor, owner=True)['captured'], 0)
        self.assertEqual(len(self.graph.nodes_of_type('Evidence')), count)
        (self.repo / 'docs/plan.txt').write_text('Later checkout text.')
        git(self.repo, 'add', 'docs')
        git(self.repo, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid', 'commit', '-qm', 'later')
        self.assertEqual(scan_source(source)[0][0]['raw'], 'First committed plan.')
        self.assertEqual(receipt['captured'], 1)
        revoke_snapshot(self.service, source['id'])
        hidden = LibraryArchive(self.graph, self.sources(), self.blobs)
        self.assertIsNone(hidden.get(docs[0]['id'], docs[0]['digest']))
        self.assertFalse(any(s['id'] == source['id'] for s in self.sources()))

    def test_large_binary_import_roundtrip_retry_and_reader_denial(self):
        data = b'\x89PNG' + b'original bytes\0' * 90000
        importer = LibraryImports(self.service, self.sources(), self.blobs)
        body = dict(request_id=str(uuid4()), name='reference.png', size=len(data), digest=hashlib.sha256(data).hexdigest())
        start = importer.begin(body); self.assertEqual(importer.begin(body), start)
        for index, offset in enumerate(range(0, len(data), CHUNK_BYTES)):
            importer.chunk(dict(upload_id=start['upload_id'], index=index,
                data_base64=base64.b64encode(data[offset:offset+CHUNK_BYTES]).decode()))
        done = importer.complete(dict(upload_id=start['upload_id']))
        self.assertEqual(importer.complete(dict(upload_id=start['upload_id'])), done)
        material = done['material']
        archive = LibraryArchive(self.graph, self.sources(), self.blobs)
        self.assertEqual(archive.original(material['id'], material['digest']), data)
        self.assertFalse(archive.get(material['id'], material['digest'])['reviewable'])
        reader_service = SimpleNamespace(**{**vars(self.service), 'graph':self.reader_graph()})
        import psycopg
        with self.assertRaises((MaterialError, psycopg.errors.InsufficientPrivilege)):
            LibraryImports(reader_service, self.sources(), self.blobs).begin({**body, 'request_id':str(uuid4())})
        with self.assertRaises(MaterialError):
            register_snapshot(reader_service, lambda p:p, self.snapshot_body())

    def test_incomplete_or_wrong_digest_upload_never_creates_material(self):
        importer = LibraryImports(self.service, self.sources(), self.blobs)
        body = dict(request_id=str(uuid4()), name='plan.txt', size=4,
                    digest=hashlib.sha256(b'good').hexdigest())
        start = importer.begin(body)
        with self.assertRaisesRegex(MaterialError, 'import_incomplete'):
            importer.complete(dict(upload_id=start['upload_id']))
        importer.chunk(dict(upload_id=start['upload_id'], index=0, data_base64=base64.b64encode(b'evil').decode()))
        with self.assertRaisesRegex(MaterialError, 'import_digest_mismatch'):
            importer.complete(dict(upload_id=start['upload_id']))
        self.assertEqual(LibraryArchive(self.graph, self.sources(), self.blobs).latest(), {})
        self.assertEqual(importer.cancel(dict(upload_id=start['upload_id']))['status'], 'cancelled')

    def test_record_capture_is_scoped_and_idempotent(self):
        idea = self.graph.put_node('Idea', dict(text='Useful remaining work.', status='queued'), {'creator':self.actor})
        catalog = MaterialsCatalog(self.sources(), self.graph, self.blobs)
        body = dict(request_id=str(uuid4()), record_id=idea.id)
        result = capture_record(self.service, catalog, body, self.actor)
        self.assertEqual(capture_record(self.service, catalog, body, self.actor), result)
        material = result['materials'][0]
        retained = catalog.archive.get(material['id'], material['digest'])
        self.assertIn('Useful remaining work.', retained['raw'])
        self.assertEqual(retained['record_digest'], idea.digest)
        from agentos.storage.project_graph import ProjectGraph
        foreign = ProjectGraph(self.database, self.scope, self.private).put_node(
            'Idea', dict(text='Private other project.'), {'creator':self.actor})
        with self.assertRaises(MaterialError):
            capture_record(self.service, catalog, dict(request_id=str(uuid4()), record_id=foreign.id), self.actor)
