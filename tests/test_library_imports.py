"""Private native uploads preserve original bytes and permission boundaries."""
import base64
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor
import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import mock
from uuid import uuid4

from tests.native_case import NativeCase
from agentos.library_imports import LibraryImports, CHUNK_BYTES
from agentos.library_archive import LibraryArchive
from agentos.library_materials import MaterialError
from agentos.storage.blobs import BlobStore
from agentos.storage.project_graph import ProjectGraph


class LibraryImportsTest(NativeCase):
    def setUp(self):
        super().setUp()
        self.tmp=TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.blobs=BlobStore(Path(self.tmp.name)/'blobs')
        self.sources=[dict(id='private-imports',mode='import',name='Imports',root=self.tmp.name)]
        self.imports=LibraryImports(SimpleNamespace(graph=self.graph),self.sources,self.blobs)

    def body(self,data=b'hello',name='notes.txt'):
        return dict(request_id=str(uuid4()),name=name,size=len(data),digest=hashlib.sha256(data).hexdigest())

    def chunks(self,ident,data):
        for index,offset in enumerate(range(0,len(data),CHUNK_BYTES)):
            self.imports.chunk(dict(upload_id=ident,index=index,data_base64=base64.b64encode(data[offset:offset+CHUNK_BYTES]).decode()))

    def test_large_original_concurrent_begin_complete_and_same_name_isolation(self):
        data=b'original image bytes'*70000; body=self.body(data,'image.png')
        def client():return LibraryImports(SimpleNamespace(graph=ProjectGraph(self.database,self.scope,self.project)),self.sources,self.blobs)
        with ThreadPoolExecutor(max_workers=2) as pool:
            starts=list(pool.map(lambda _:client().begin(body),range(2)))
        ident=starts[0]['upload_id'];self.assertEqual(ident,starts[1]['upload_id'])
        self.chunks(ident,data)
        with ThreadPoolExecutor(max_workers=2) as pool:
            ends=list(pool.map(lambda _:client().complete(dict(upload_id=ident)),range(2)))
        self.assertEqual(ends[0]['material'],ends[1]['material'])
        archive=LibraryArchive(self.graph,self.sources,self.blobs);material=ends[0]['material']
        self.assertEqual(archive.original(material['id'],material['digest']),data)
        self.assertFalse(archive.get(material['id'],material['digest'])['reviewable'])
        other=b'different';second=self.imports.begin(self.body(other,'image.png'))['upload_id']
        self.chunks(second,other);result=self.imports.complete(dict(upload_id=second))
        self.assertNotEqual(result['material']['id'],material['id'])
        self.assertEqual(archive.original(material['id'],material['digest']),data)

    def test_chunk_replay_conflict_missing_and_digest_failure(self):
        body=self.body();ident=self.imports.begin(body)['upload_id']
        with self.assertRaisesRegex(MaterialError,'import_incomplete'):self.imports.complete(dict(upload_id=ident))
        self.chunks(ident,b'hello');self.chunks(ident,b'hello')
        with self.assertRaisesRegex(MaterialError,'chunk_conflict'):self.chunks(ident,b'other')
        with self.assertRaisesRegex(MaterialError,'request_conflict'):self.imports.begin({**body,'name':'other.txt'})
        bad=self.imports.begin(self.body(b'right'))['upload_id'];self.chunks(bad,b'wrong')
        with self.assertRaisesRegex(MaterialError,'digest_mismatch'):self.imports.complete(dict(upload_id=bad))
        self.assertEqual(LibraryArchive(self.graph,self.sources,self.blobs).records(),[])

    def test_project_owner_source_and_cancellation_boundaries(self):
        ident=self.imports.begin(self.body())['upload_id']
        foreign=LibraryImports(SimpleNamespace(graph=ProjectGraph(self.database,self.scope,self.private)),self.sources,self.blobs)
        with self.assertRaisesRegex(MaterialError,'import_unavailable'):foreign.status(ident)
        denied=LibraryImports(SimpleNamespace(graph=self.reader_graph()),self.sources,self.blobs)
        with self.assertRaisesRegex(MaterialError,'owner_required'):denied.status(ident)
        self.identities.membership(self.scope.workspace,self.project,self.reader,'owner')
        with self.assertRaisesRegex(MaterialError,'import_unavailable'):denied.status(ident)
        with self.assertRaisesRegex(MaterialError,'import_unavailable'):denied.cancel(dict(upload_id=ident))
        missing=LibraryImports(SimpleNamespace(graph=self.graph),[],self.blobs)
        with self.assertRaisesRegex(MaterialError,'source_unavailable'):missing.complete(dict(upload_id=ident))
        self.assertEqual(self.imports.cancel(dict(upload_id=ident))['status'],'cancelled')
        self.assertEqual(self.imports.cancel(dict(upload_id=ident))['status'],'cancelled')
        with self.assertRaisesRegex(MaterialError,'import_closed'):self.chunks(ident,b'hello')
        with self.assertRaisesRegex(MaterialError,'import_closed'):self.imports.complete(dict(upload_id=ident))

    def test_strict_fields_limits_and_pending_bound(self):
        for values in (dict(name='../bad'),dict(name='/bad'),dict(name='bad\\name'),dict(size=True),dict(size=16777217),dict(digest='bad')):
            with self.assertRaises(MaterialError):self.imports.begin({**self.body(),**values})
        ident=self.imports.begin(self.body())['upload_id']
        for values in (dict(index=-1,data_base64=''),dict(index=0,data_base64='not base64!'),dict(index=0,data_base64='aA==')):
            with self.assertRaises(MaterialError):self.imports.chunk(dict(upload_id=ident,**values))
        for _ in range(31):self.imports.begin(self.body())
        with self.assertRaisesRegex(MaterialError,'import_limit'):self.imports.begin(self.body())
        self.imports.cancel(dict(upload_id=ident));self.imports.begin(self.body())

    def test_empty_text_original_and_read_only_status(self):
        ident=self.imports.begin(self.body(b''))['upload_id']
        before=self.graph.mutation_token();self.imports.status(ident)
        self.assertEqual(before,self.graph.mutation_token())
        result=self.imports.complete(dict(upload_id=ident));material=result['material']
        self.assertEqual(LibraryArchive(self.graph,self.sources,self.blobs).original(material['id'],material['digest']),b'')

    def test_owner_demoted_before_mutation_transaction_cannot_write(self):
        ident=self.imports.begin(self.body())['upload_id']
        self.chunks(ident,b'hello')
        empty=self.imports.begin(self.body())['upload_id']
        original=self.graph.transaction
        @contextmanager
        def demoted_transaction():
            self.identities.membership(self.scope.workspace,self.project,self.scope.principal,'writer')
            with original() as tx:yield tx
        actions=[lambda:self.imports.begin(self.body()),
                 lambda:self.chunks(empty,b'hello'),
                 lambda:self.imports.complete(dict(upload_id=ident)),
                 lambda:self.imports.cancel(dict(upload_id=ident))]
        for action in actions:
            before={node.id for node in self.graph.nodes_of_type('Evidence')}
            with mock.patch.object(self.graph,'transaction',demoted_transaction):
                with self.assertRaisesRegex(MaterialError,'owner_required'):action()
            self.identities.membership(self.scope.workspace,self.project,self.scope.principal,'owner')
            self.assertEqual({node.id for node in self.graph.nodes_of_type('Evidence')},before)
        self.assertEqual(self.imports.status(ident)['status'],'pending')
        self.assertEqual(LibraryArchive(self.graph,self.sources,self.blobs).records(),[])
