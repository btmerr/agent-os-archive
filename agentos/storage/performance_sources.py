"""Read-only, bounded observations using the existing PostgreSQL runtime role."""

import os

from .projections import VERSION


def rows_bytes(conn, workspace):
    row = conn.execute("SELECT datid,stats_reset,pg_postmaster_start_time() AS started,"
        "current_setting('track_counts') AS enabled,current_setting('block_size')::int AS block_size,"
        "tup_returned,tup_fetched,tup_inserted,tup_updated,tup_deleted,blks_read,blks_hit,deadlocks "
        "FROM pg_stat_database WHERE datname=current_database()").fetchone()
    if row is None or row['enabled'] != 'on':
        return dict(available=False, reason='counters_unavailable', reset=None, values=None)
    reset_at = row.pop('stats_reset')
    reset = [row.pop('datid'), str(row.pop('started')), str(reset_at) if reset_at else None]
    row.pop('enabled')
    row['logical_block_read_bytes'] = row['blks_read'] * row['block_size']
    row['logical_block_hit_bytes'] = row['blks_hit'] * row['block_size']
    return dict(available=True, reset=reset, values=row)


def locks(conn, workspace):
    rows = conn.execute("SELECT a.pid,extract(epoch FROM a.backend_start)::float8 AS backend_start,"
        "a.wait_event,extract(epoch FROM (clock_timestamp()-min(l.waitstart)))::float8 AS wait_seconds "
        "FROM pg_stat_activity a LEFT JOIN pg_locks l ON l.pid=a.pid AND NOT l.granted "
        "WHERE a.datname=current_database() AND a.usesysid=(SELECT oid FROM pg_roles WHERE rolname=current_user) "
        "AND a.wait_event_type='Lock' AND a.pid<>pg_backend_pid() "
        "GROUP BY a.pid,a.backend_start,a.wait_event ORDER BY a.pid LIMIT 33").fetchall()
    return dict(available=True, reset='current_sample', values=dict(
        observed_blocked_sessions=min(len(rows), 32), truncated=len(rows) > 32,
        limit=32, wait_age_source='pg_locks.waitstart; null means unknown', sessions=rows[:32]))


def lag(conn, workspace):
    row = conn.execute("SELECT h.position AS journal_head,g.id AS generation,g.position AS checkpoint,"
        "g.version,(g.error IS NOT NULL) AS projection_error FROM journal_heads h "
        "LEFT JOIN projection_generations g ON g.workspace_id=h.workspace_id AND g.state='active' "
        "WHERE h.workspace_id=%s", (workspace,)).fetchone()
    if row is None:
        return dict(available=False, reason='journal_head_unavailable', reset=None, values=None)
    row['generation'] = str(row['generation']) if row['generation'] else None
    usable = row['checkpoint'] is not None and row['version'] == VERSION and row['checkpoint'] <= row['journal_head']
    row['projection_error'] = row['projection_error'] if row['generation'] else None
    row['position_lag'] = row['journal_head'] - row['checkpoint'] if usable else None
    row['fresh'] = usable and row['position_lag'] == 0 and not row['projection_error']
    row['checkpoint_available'] = usable
    row['portfolio_source'] = 'authoritative_missions'
    return dict(available=True, reset=row['generation'], values=row)


def pending(conn, workspace):
    rows = conn.execute("SELECT e.state,count(*) AS count,"
        "max(extract(epoch FROM (transaction_timestamp()-j.recorded_at)))::float8 AS oldest_intent_seconds,"
        "count(*) FILTER (WHERE e.state='claimed' AND e.lease_until<=transaction_timestamp()) AS expired_claims "
        "FROM effects e LEFT JOIN journal j ON j.workspace_id=e.workspace_id AND j.position=e.source_position "
        "WHERE e.workspace_id=%s AND e.state IN ('pending','claimed','ambiguous') GROUP BY e.state",
        (workspace,)).fetchall()
    observed = {row.pop('state'): row for row in rows}
    values = {state: observed.get(state, dict(count=0, oldest_intent_seconds=None, expired_claims=0))
              for state in ('pending', 'claimed', 'ambiguous')}
    return dict(available=True, reset='current_gauge', values=dict(states=values,
        age_source='source journal recorded_at; age since intent', claim_age_seconds=None))


def storage(conn, workspace):
    row = conn.execute("SELECT pg_database_size(current_database()) AS database_bytes,"
        "wal_bytes::bigint AS generated_wal_bytes,stats_reset,pg_postmaster_start_time() AS started "
        "FROM pg_stat_wal").fetchone()
    reset_at = row.pop('stats_reset')
    reset = [str(row.pop('started')), str(reset_at) if reset_at else None]
    return dict(available=True, reset=reset, values=row,
        generated_wal_scope='cluster_all_databases', retained_wal=dict(available=False,
            bytes=None, reason='not_observable_with_runtime_privileges'))


def free_disk(root):
    try:
        fs = os.statvfs(root)
        return dict(available=True, available_bytes=fs.f_bavail * fs.f_frsize,
                    scope='local_state_filesystem')
    except OSError:
        return dict(available=False, available_bytes=None, scope='local_state_filesystem')


def pool(database):
    stats = database.pool.get_stats()
    return dict(size=stats.get('pool_size'), available=stats.get('pool_available'),
        in_use_or_connecting=stats['pool_size'] - stats['pool_available'],
        waiting=stats.get('requests_waiting'), acquired_requests=stats.get('requests_num', 0),
        queued_requests=stats.get('requests_queued', 0), acquire_wait_ms=stats.get('requests_wait_ms', 0),
        acquire_errors=stats.get('requests_errors', 0), acquisition_timeouts=database.query_metrics.pool_timeouts)


SOURCES = {
    'rows_bytes': (rows_bytes, 'pg_stat_database', 'database', 'cumulative'),
    'locks': (locks, 'pg_stat_activity + pg_locks', 'database_own_role', 'sampled_gauge'),
    'lag': (lag, 'journal_heads + projection_generations', 'workspace', 'gauge'),
    'pending_effects': (pending, 'effects + journal', 'authorized_projects', 'gauge'),
    'storage': (storage, 'pg_database_size + pg_stat_wal', 'database_and_cluster', 'gauge_and_cumulative'),
}


def delta(current, previous, fields, *, signed=()):
    """Deltas need the same reset identity and scope and two known values."""
    valid = (previous and current['available'] and previous.get('available')
             and current['reset'] == previous.get('reset') and current['scope'] == previous.get('scope'))
    if not valid:
        return dict(available=False, reason='baseline_or_reset', values=None)
    seconds = current['observed_at'] - previous['observed_at']
    values = {key: current['values'][key] - previous['values'][key] for key in fields}
    if seconds <= 0 or any(value < 0 for key, value in values.items() if key not in signed):
        return dict(available=False, reason='baseline_or_reset', values=None)
    return dict(available=True, interval_seconds=seconds, values=values)
