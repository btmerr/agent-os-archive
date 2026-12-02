"""Historical GitHub caches and current project quota evidence, never retry grants."""

import json
import math

from agentos.ids import content_digest
from .database import StorageError, require_project
from .journal import envelopes

BASELINE = 'github.cache_baseline'
TABLES = {'github_pr_observations', 'github_quota_observation'}


def source_key(table, row):
    if table == 'github_pr_observations':
        if (set(row) != {'repository', 'pull_number', 'observed_at', 'base_commit'}
                or not isinstance(row['repository'], str) or not row['repository']
                or type(row['pull_number']) is not int or row['pull_number'] <= 0
                or type(row['observed_at']) is not int
                or row['base_commit'] is not None and not isinstance(row['base_commit'], str)):
            raise StorageError('storage.github_pr_cache_invalid')
        return [row['repository'], row['pull_number']]
    if table != 'github_quota_observation' or set(row) != {'singleton', 'snapshot_json'} or row['singleton'] != 1 or not isinstance(row['snapshot_json'], str):
        raise StorageError('storage.github_quota_cache_invalid')
    return [1]


def stream(table, project, key):
    return f'github-cache:{project}:{table}:' + content_digest(key)


def quota_snapshot(graph):
    # Imported account-wide quota is visible only with complete workspace
    # membership. Project cooldowns remain scoped to their recorded project.
    with graph.database.transaction(graph.scope) as conn:
        require_project(conn, graph.scope, graph.project)
        row = conn.execute("SELECT body FROM journal WHERE workspace_id=%s AND project_id=%s AND "
            "(kind='github.cooldown_observed' OR (kind=%s AND stream=%s AND agentos.workspace_visibility_complete())) "
            "ORDER BY position DESC LIMIT 1", (graph.scope.workspace, graph.project, BASELINE,
                stream('github_quota_observation', graph.project, [1]))).fetchone()
        if row is None:
            return None, False
        fact = json.loads(bytes(row['body']))
        if fact['kind'] == 'github.cooldown_observed':
            return fact['payload']['quota'], False
        if graph.blobs is None:
            return None, True
        archive = graph.blobs.read_json(fact['payload']['legacy_ref'])
        try:
            snapshot = json.loads(archive['row']['snapshot_json'])
        except (TypeError, ValueError):
            return None, True
        return snapshot if isinstance(snapshot, dict) else None, True


def quota_status(graph, now, *, count_holds=True):
    from agentos.doctor import GITHUB_QUOTA_FRESH_SECONDS

    unknown = {'status': 'unknown', 'freshness': 'unknown', 'observed_at': None,
        'age_seconds': None, 'graphql': None, 'core': None, 'deferred_delivery_count': None,
        'next_retry_at': None, 'deferrals_status': 'deferred', 'retry_authorized': False}
    from .deferrals import open_holds

    # Open holds are counted whatever the snapshot says; counting one never
    # authorizes its retry. The shallow doctor defers the count: it reads no
    # hold table or Decision edges (tests.test_skillscan.DoctorSectionTest).
    if count_holds:
        holds = open_holds(graph)
        unknown |= {'deferred_delivery_count': holds['count'], 'next_retry_at': holds['next_retry_at']}
    snapshot, imported = quota_snapshot(graph)
    observed = snapshot.get('observed_at') if snapshot else None
    if (type(observed) not in (int, float) or not math.isfinite(observed)):
        return {**unknown, 'imported': imported}
    age = now - observed
    stale = imported or not 0 <= age <= GITHUB_QUOTA_FRESH_SECONDS
    return {**unknown, 'status': 'stale' if stale else 'exhausted' if snapshot.get('exhausted') else 'available',
        'freshness': 'stale' if stale else 'fresh', 'observed_at': observed, 'age_seconds': max(0, int(age)),
        'graphql': snapshot.get('graphql'), 'core': snapshot.get('core'), 'imported': imported}


def verify(conn, workspace, blobs):
    counts, seen, references = {table: 0 for table in TABLES}, set(), []
    for fact in envelopes(conn, workspace, BASELINE):
        payload = fact['payload']
        archive = blobs.read_json(payload['legacy_ref'])
        table, row = archive['table'], archive['row']
        key = source_key(table, row)
        identity = stream(table, fact['project'], key)
        if (set(archive) != {'schema', 'table', 'project', 'row'}
                or archive['schema'] != 'agentos.legacy-github-cache.v1' or archive['project'] != fact['project']
                or fact['version'] != 0 or fact['stream'] != identity or identity in seen
                or payload != {'table': table, 'key': key, 'legacy_ref': payload['legacy_ref'], 'expired': True}):
            raise StorageError('storage.github_cache_archive_mismatch')
        seen.add(identity)
        references.append(payload['legacy_ref'])
        counts[table] += 1
    receipts = list(envelopes(conn, workspace, 'github.caches_imported'))
    if seen or receipts:
        graphs = list(envelopes(conn, workspace, 'graph.imported'))
        if len(receipts) != 1 or len(graphs) != 1:
            raise StorageError('storage.github_cache_import_incomplete')
        reference = graphs[0]['payload']['manifest_ref']
        if receipts[0]['payload'] != {'rows': counts, 'graph_manifest_ref': reference, 'observations_expired': True}:
            raise StorageError('storage.github_cache_receipt_mismatch')
        blobs.read(reference)
        references.append(reference)
    return {'equal': True, 'rows': counts, 'references_verified': len(references)}
