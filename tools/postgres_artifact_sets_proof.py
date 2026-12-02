"""Preserve multiple prompt indexes, duplicate digests and distinct metadata."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
import sqlite3
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentos.storage import artifact_sets, recovery
from agentos.storage.artifact_import import load
from agentos.storage.blobs import BlobStore
from agentos.storage.database import Database, Scope, StorageError
from tools.postgres_artifact_import_proof import fixture
from tools.postgres_core_proof import rejected
from tools.postgres_rehearsal import native_fixture, scoped_identity, restored_native_fixture, proof_cli


def prove(binaries):
    import psycopg
    from psycopg.conninfo import make_conninfo
    with TemporaryDirectory(prefix='aos-artifact-sets-') as directory, native_fixture(binaries) as (dsn, admin):
        root = Path(directory)
        first, second = fixture(root / 'first')
        assert fixture(root / 'second') == (first, second)
        with sqlite3.connect(root / 'second/artifacts.db') as index:
            index.execute('UPDATE artifacts SET meta=? WHERE digest=?', ('{ "source": "second", "preserve": true }', first))
        scope, reader, project, private = scoped_identity(admin, 'multiple prompt indexes')
        blobs = BlobStore(root / 'bodies')
        sources = {name: {'root': root / name, 'projects': {first: project, second: private}}
                   for name in ('first', 'second')}
        def adopt(conn=admin, identity=scope, selected=sources):
            return artifact_sets.import_sets(conn, selected, identity, anchor_project=project, blobs=blobs)
        before = recovery.verify(admin, scope.workspace, blobs)
        rejected(StorageError, lambda: adopt(selected={'first': {'root': root / 'first', 'projects': {first: project}}}))
        rejected(psycopg.errors.InsufficientPrivilege, lambda: adopt(identity=Scope(scope.workspace, reader)))
        original_append = artifact_sets.append
        def interrupted(*args, **kwargs):
            if kwargs['kind'] == artifact_sets.SET_KIND:
                raise RuntimeError('fixture final receipt failure')
            return original_append(*args, **kwargs)
        with patch.object(artifact_sets, 'append', interrupted):
            rejected(RuntimeError, adopt)
        assert recovery.verify(admin, scope.workspace, blobs) == before
        def concurrent(_):
            with psycopg.connect(dsn, autocommit=True) as conn:
                try:
                    return adopt(conn=conn)
                except StorageError as exc:
                    assert str(exc) == 'storage.artifact_import_target_not_empty'
        with ThreadPoolExecutor(max_workers=2) as workers:
            results = list(workers.map(concurrent, range(2)))
        assert sum(result is not None for result in results) == 1
        imported = next(result for result in results if result is not None)
        assert imported['rows'] == 4 and imported['source_indexes'] == 2, imported
        database = Database(make_conninfo(dsn, user='aos_runtime'))
        try:
            with database.transaction(Scope(scope.workspace, reader)) as conn:
                assert load(conn, Scope(scope.workspace, reader), project, first, blobs) == 'first fixture prompt'
                assert load(conn, Scope(scope.workspace, reader), project, second, blobs) is None
            with psycopg.connect(make_conninfo(dsn, user='aos_runtime'), autocommit=True) as runtime:
                rejected(StorageError, lambda: adopt(conn=runtime))
        finally:
            database.close()
        with admin.transaction():
            receipts = list(artifact_sets.envelopes(admin, scope.workspace, artifact_sets.SET_KIND))
        indexes = receipts[0]['payload']['sources']
        assert all(blobs.read(item['index_ref']) == (root / item['name'] / 'artifacts.db').read_bytes() for item in indexes)
        reference = indexes[0]['index_ref']
        path = blobs.root / reference['sha256']
        original = path.read_bytes()
        path.write_bytes(b'corrupt fixture index')
        rejected(StorageError, lambda: recovery.verify(admin, scope.workspace, blobs))
        path.write_bytes(original)
        references = [dict(sha256=path.name, bytes=path.stat().st_size) for path in blobs.root.iterdir() if path.is_file()]
        with restored_native_fixture(binaries, admin, scope.workspace, root, blobs, references):
            pass
        return dict(schema='agentos.artifact-sets-proof.v1', distinct_source_metadata=True,
                    atomic_import_and_concurrent_exclusion=True, project_denial=True,
                    original_indexes_and_compressed_bytes_restored=True, providers_invoked=False, production_connected=False)


if __name__ == '__main__':
    proof_cli(prove, __doc__)
