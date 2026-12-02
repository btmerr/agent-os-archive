"""Retain remote-health timestamps and parks from a verified SQLite snapshot."""

from agentos.postgres_import import _private_snapshot
from agentos.runner.remote import redact_secret_material
from .bookkeeping import require_coverage
from .database import StorageError, require_project
from .graph import verify as verify_graph
from .journal import append
from .remote_health import HEALTH, _stream, validated, verify
from .workflow_source import graph_manifest


def import_remote_health(conn, snapshot, scope, *, anchor_project, blobs):
    from psycopg.rows import dict_row

    with _private_snapshot(snapshot) as graph, conn.transaction():
        source = graph.operational()
        captured = ([dict(row) for row in source.execute('SELECT * FROM remote_pool_health ORDER BY host,engine')]
            if source.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='remote_pool_health'").fetchone() else [])
        conn.execute('SET LOCAL search_path TO agentos,pg_catalog')
        if not conn.execute("SELECT pg_has_role(current_user,nspowner,'MEMBER') FROM pg_namespace WHERE nspname='agentos'").fetchone()[0]:
            raise StorageError('storage.remote_health_admin_required')
        conn.execute("SELECT set_config('agentos.workspace_id',%s,true),set_config('agentos.principal_id',%s,true)",
                     (str(scope.workspace), str(scope.principal)))
        with conn.cursor(row_factory=dict_row) as runtime:
            require_project(runtime, scope, anchor_project, write=True)
            require_coverage(runtime)
            if runtime.execute("SELECT 1 FROM journal WHERE workspace_id=%s AND kind IN "
                "('remote.pool_health','remote.registry_observed','remote.health_imported') LIMIT 1", (scope.workspace,)).fetchone():
                raise StorageError('storage.remote_health_target_not_empty')
            manifest_ref = blobs.put_json(graph_manifest(conn, source, scope.workspace, blobs))
            if not graph.verify_integrity()['healthy'] or not verify_graph(conn, scope.workspace)['healthy']:
                raise StorageError('storage.remote_health_graph_unhealthy')
            references = []
            for row in captured:
                body = validated(row)
                reference = blobs.put_json({'schema': 'agentos.legacy-remote-health.v1', 'project': str(anchor_project), 'row': row})
                body.update(reason=redact_secret_material(body['reason'])[:300], imported=True, legacy_ref=reference)
                append(runtime, scope, anchor_project, stream=_stream(anchor_project, row['host'], row['engine']),
                    version=0, kind=HEALTH, payload=body)
                references.append(reference)
            append(runtime, scope, anchor_project, stream='legacy:remote-health', version=0, kind='remote.health_imported',
                payload={'rows': len(captured), 'graph_manifest_ref': manifest_ref, 'positive_observations_expired': True,
                         'parked_rows_retained': sum(bool(row['parked']) for row in captured)})
        verify(conn, scope.workspace, blobs)
        return {'rows': len(captured), 'source_archives': references, 'graph_manifest_ref': manifest_ref,
                'positive_observations_expired': True, 'parked_rows_retained': sum(bool(row['parked']) for row in captured)}
