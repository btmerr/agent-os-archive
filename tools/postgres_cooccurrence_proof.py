"""Atomic native cache replacement, retained history and cold restore."""

from pathlib import Path
from tempfile import TemporaryDirectory
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentos.storage.blobs import BlobStore
from agentos.storage.database import Database
from agentos.storage.project_graph import ProjectGraph
from tools.postgres_cooccurrence_checks import exercise_cooccurrence
from tools.postgres_rehearsal import native_fixture, scoped_identity, restored_native_fixture, proof_cli


def pairs(graph):
    return {(node.id, other.id, edge.method, edge.weight)
        for node in graph.nodes_of_type('Mission')
        for edge, other in graph.neighbors(node.id, kind='derived')}


def prove(binaries):
    from psycopg.conninfo import make_conninfo
    with TemporaryDirectory(prefix='aos-cache-rebuild-') as directory, native_fixture(binaries) as (dsn, admin):
        scope, reader, _, _ = scoped_identity(admin, 'cache recovery')
        database = Database(make_conninfo(dsn, user='aos_runtime'))
        try:
            graph = exercise_cooccurrence(admin, database, scope, reader)
            expected, project = pairs(graph), graph.project
        finally:
            database.close()
        root = Path(directory)
        blobs = BlobStore(root / 'bodies')
        with restored_native_fixture(binaries, admin, scope.workspace, root, blobs, []) as (restored, _):
            database = Database(make_conninfo(restored.info.dsn, user='aos_runtime'))
            try:
                assert pairs(ProjectGraph(database, scope, project)) == expected
            finally:
                database.close()
        return dict(schema='agentos.cooccurrence-proof.v1', atomic_replacement=True, failed_rebuild_keeps_prior=True,
                    reader_and_project_isolation=True, old_edges_retained=True, cold_restore=True,
                    providers_invoked=False, production_connected=False)


if __name__ == '__main__':
    proof_cli(prove, __doc__)
