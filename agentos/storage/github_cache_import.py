"""Preserve expired PR/quota caches with exact source timestamps and project mapping."""

from agentos.postgres_import import _private_snapshot
from .bookkeeping import require_coverage
from .database import StorageError, require_project
from .github_cache import BASELINE, TABLES, source_key, stream, verify
from .graph import verify as verify_graph
from .journal import append
from .workflow_source import graph_manifest


def import_caches(conn, snapshot, scope, *, pull_projects, anchor_project, blobs):
    from psycopg.rows import dict_row

    pull_projects = dict(pull_projects)
    with _private_snapshot(snapshot) as graph, conn.transaction():
        source = graph.operational()
        available = {row[0] for row in source.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        rows = {table: [dict(row) for row in source.execute(f'SELECT * FROM {table} ORDER BY 1,2')]
                if table in available else [] for table in sorted(TABLES)}
        if set(pull_projects) != {tuple(source_key('github_pr_observations', row)) for row in rows['github_pr_observations']}:
            raise StorageError('storage.github_cache_mapping_mismatch')
        conn.execute('SET LOCAL search_path TO agentos,pg_catalog')
        if not conn.execute("SELECT pg_has_role(current_user,nspowner,'MEMBER') FROM pg_namespace WHERE nspname='agentos'").fetchone()[0]:
            raise StorageError('storage.github_cache_admin_required')
        conn.execute("SELECT set_config('agentos.workspace_id',%s,true),set_config('agentos.principal_id',%s,true)",
                     (str(scope.workspace), str(scope.principal)))
        with conn.cursor(row_factory=dict_row) as runtime:
            for project in {anchor_project, *pull_projects.values()}:
                require_project(runtime, scope, project, write=True)
            require_coverage(runtime)
            if runtime.execute("SELECT 1 FROM journal WHERE workspace_id=%s AND kind IN "
                "('github.cache_baseline','github.caches_imported','github.cooldown_observed','github.poll_completed') LIMIT 1",
                (scope.workspace,)).fetchone():
                raise StorageError('storage.github_cache_target_not_empty')
            manifest = graph_manifest(conn, source, scope.workspace, blobs)
            manifest_ref = blobs.put_json(manifest)
            if not graph.verify_integrity()['healthy'] or not verify_graph(conn, scope.workspace)['healthy']:
                raise StorageError('storage.github_cache_graph_unhealthy')
            references = []
            for table, group in rows.items():
                for row in group:
                    key = source_key(table, row)
                    project = pull_projects[tuple(key)] if table == 'github_pr_observations' else anchor_project
                    if table == 'github_pr_observations':
                        linked = source.execute("SELECT id FROM nodes WHERE type='PullRequest' AND json_extract(payload,'$.repository')=? "
                            "AND json_extract(payload,'$.number')=?", key).fetchall()
                        if any(manifest['node_projects'][node[0]] != str(project) for node in linked):
                            raise StorageError('storage.github_cache_project_mismatch')
                    archive = blobs.put_json({'schema': 'agentos.legacy-github-cache.v1', 'table': table,
                                              'project': str(project), 'row': row})
                    append(runtime, scope, project, stream=stream(table, project, key), version=0, kind=BASELINE,
                        payload={'table': table, 'key': key, 'legacy_ref': archive, 'expired': True})
                    references.append(archive)
            counts = {table: len(group) for table, group in rows.items()}
            append(runtime, scope, anchor_project, stream='legacy:github-caches', version=0, kind='github.caches_imported',
                payload={'rows': counts, 'graph_manifest_ref': manifest_ref, 'observations_expired': True})
        verify(conn, scope.workspace, blobs)
        return {'rows': counts, 'source_archives': references, 'graph_manifest_ref': manifest_ref, 'observations_expired': True}
