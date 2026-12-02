"""Queue one durable, evidence-bearing Idea per full SQL shape on health sweeps.

Collection is optional, bounded and outside graph writes. PostgreSQL statistics
are database/own-role evidence, not a claim of per-project query attribution.
Only the configured core repository/project receives these diagnostic Ideas.
"""

import hashlib
import json
import os
from pathlib import Path
import re
import time

from .errors import ServiceError
from .log_signals import normalized_statement, read_state, redact_line, FAMILY_WINDOW, STATEMENT_CHARS
from .storage.database import budget_timeouts, require_project
from .storage.performance_history import statement_history, read_long_holds, STATEMENT_ROWS

WEEK = 7 * 86400
WEEKLY_REGRESSION_RATIO = 2.0
WINDOW_TOLERANCE = 300
MAX_IDEAS = 8
MAX_PLANS = 3
PLAN_CHARS = 12000
CREATOR = 'agentos:slowdown-ideas'
#: An Idea's evidence refreshes at most this often unless a new trigger appears.
#: The sweep runs every 30 s; refreshing on every changed counter held the
#: workspace writer lock up to 18 s, 69 times in 13 minutes (2026-11-24).
REFRESH_SECONDS = 6 * 3600
# A statement with no slow observation for this long has its Idea retired.
# It must exceed REFRESH_SECONDS: a statement still slow writes evidence at
# least that often. The same statement slowing again reopens a new Idea.
QUIET_SECONDS = 12 * 3600
CLOSE_INTERVAL = 3600
CLOSE_LIMIT = 50
CLOSE_SECONDS = 120
IDENTITY, EVIDENCE = 'database.slowdown_identity', 'database.slowdown_evidence'
CLOSED, REOPENED = 'database.slowdown_closed', 'database.slowdown_reopened'
_closed_at = {}
LOCK_STATEMENT = 'SELECT position FROM journal_heads WHERE workspace_id=%s FOR UPDATE'


def unavailable(reason):
    return dict(available=False, reason=reason)


def _read(graph, reader):
    if graph.database.transaction_active:
        raise RuntimeError('slowdown.collection_inside_transaction')
    with graph.database.query_metrics.suspended():
        with graph.database.transaction(graph.scope, snapshot=True,
                pool_timeout=0.05, statement_timeout_ms=250) as conn:
            require_project(conn, graph.scope, graph.project)
            conn.execute('SET TRANSACTION READ ONLY')
            return reader(conn)


def statement_snapshot(graph, now):
    """Own-role, full-text counters; absent/denied extensions are unknown."""
    def observe(conn):
        present = conn.execute("SELECT to_regclass('public.pg_stat_statements') AS present").fetchone()
        if not present['present']:
            return unavailable('pg_stat_statements_unavailable')
        reset = conn.execute('SELECT stats_reset FROM public.pg_stat_statements_info').fetchone()
        rows = conn.execute('SELECT queryid::text AS identity,stats_since,calls,total_exec_time AS total_ms,query '
            'FROM public.pg_stat_statements WHERE dbid=(SELECT oid FROM pg_database WHERE datname=current_database()) '
            'AND userid=(SELECT oid FROM pg_roles WHERE rolname=current_user) AND length(query)<=%s '
            'ORDER BY total_exec_time DESC,queryid LIMIT %s', (STATEMENT_CHARS, STATEMENT_ROWS)).fetchall()
        shapes = {}
        for row in rows:
            shape = normalized_statement(row['query'])
            if shape is None:
                continue
            item = shapes.setdefault(shape, dict(statement=shape, calls=0, total_ms=0., incarnations=[]))
            item['calls'] += int(row['calls'])
            item['total_ms'] += float(row['total_ms'])
            item['incarnations'].append([row['identity'], str(row['stats_since'])])
        for item in shapes.values():
            item['incarnations'].sort()
        return dict(available=True, observed_at=now, reset=str(reset['stats_reset']) if reset['stats_reset'] else None, statements=list(shapes.values()),
                    source='pg_stat_statements: database, own runtime role, all projects')
    try:
        return _read(graph, observe)
    except Exception:
        return unavailable('statement_statistics_collection_failed')


def weekly_regressions(samples):
    """Compare consecutive seven-day counter differences, never means of means.

    Daily sampling tolerates five minutes of sweep jitter. A missing day,
    unknown reset, eviction, counter decrease or different membership is a gap.
    """
    if not samples:
        return []
    end = samples[-1]
    anchors = []
    for age in (2 * WEEK, WEEK):
        matches = [row for row in samples if abs(end['observed_at'] - row['observed_at'] - age) <= WINDOW_TOLERANCE]
        if not matches:
            return []
        anchors.append(min(matches, key=lambda row: abs(end['observed_at'] - row['observed_at'] - age)))
    start, middle = anchors
    relevant = [row for row in samples if start['observed_at'] <= row['observed_at'] <= end['observed_at']]
    if not end.get('reset') or any(row.get('reset') != end['reset'] for row in relevant):
        return []
    maps = [{row['statement']: row for row in sample.get('statements', [])} for sample in relevant]
    result = []
    for shape in maps[-1]:
        series = [mapping.get(shape) for mapping in maps]
        if not _continuous(series):
            continue
        a, b, c = (next(row for row in sample['statements'] if row['statement'] == shape)
                   for sample in (start, middle, end))
        before_calls, calls = b['calls'] - a['calls'], c['calls'] - b['calls']
        if before_calls <= 0 or calls <= 0:
            continue
        previous_mean = (b['total_ms'] - a['total_ms']) / before_calls
        mean = (c['total_ms'] - b['total_ms']) / calls
        if previous_mean > 0 and mean > previous_mean * WEEKLY_REGRESSION_RATIO:
            result.append(dict(statement=shape, trigger='weekly_regression', calls=calls, mean_ms=mean,
                window=dict(start=middle['observed_at'], end=end['observed_at'], units='seconds'),
                previous=dict(calls=before_calls, mean_ms=previous_mean, start=start['observed_at'],
                              end=middle['observed_at']), threshold_ratio=WEEKLY_REGRESSION_RATIO))
    return result


def _continuous(series):
    if any(row is None for row in series):
        return False
    if not series[0].get('incarnations') or any(row.get('incarnations') != series[0]['incarnations'] for row in series):
        return False
    return all(b['calls'] >= a['calls'] and b['total_ms'] >= a['total_ms'] for a, b in zip(series, series[1:]))


def explain(graph, shape):
    """Plan a sanitized shape, with generic placeholders, never ANALYZE.

    Unsupported/multi-statement/functional SQL remains evidence with an
    explicit reason. In particular never plan EXPLAIN from a captured log.
    """
    if not shape.startswith('select ') or ';' in shape or '<redacted>' in shape:
        return unavailable('plan_requires_single_select_shape')
    if re.search(r'(?:[\w$]+|"(?:[^"]|"")*")\s*\(', shape):
        return unavailable('plan_function_or_complex_expression_not_supported')
    index = 0
    def parameter(match):
        nonlocal index
        index += 1
        return '$' + str(index)
    # Quoted identifiers may contain a question mark; never rewrite those.
    query = re.sub(r'"(?:[^"]|"")*"|\?', lambda m: m[0] if m[0].startswith('"') else parameter(m), shape)
    try:
        def plan(conn):
            # Text output transfers at most PLAN_CHARS and the read timeout
            # bounds planner work. No observed SQL is issued on its own.
            with conn.cursor() as cursor:
                cursor.execute('EXPLAIN (FORMAT TEXT, GENERIC_PLAN TRUE) ' + query)
                lines, size = [], 0
                while rows := cursor.fetchmany(32):
                    for row in rows:
                        text = next(iter(row.values()))
                        # Plans can show constants from policies/views; SQL
                        # normalization removes those as well as secrets.
                        safe = normalized_statement(str(text)) or '[plan line unavailable]'
                        lines.append(safe[:PLAN_CHARS - size])
                        size += len(lines[-1])
                        if size >= PLAN_CHARS:
                            return dict(available=True, text='\n'.join(lines), truncated=True, analyze=False)
                return dict(available=True, text='\n'.join(lines), truncated=False, analyze=False)
        return _read(graph, plan)
    except Exception:
        return unavailable('explain_collection_failed')


def _stack(rows):
    """Top exact-shape logged stack; never attribute an unrelated traceback."""
    matching = [row for row in rows if row.get('stack')]
    if not matching:
        return unavailable('no_matching_logged_stack')
    row = max(matching, key=lambda row: row.get('stack_count', row.get('count', 1)))
    return dict(available=True, count=row.get('stack_count', row.get('count', 1)), frames=[
        redact_line(str(frame))[:200] for frame in row['stack'][:12]])


def observations(root, snapshot, samples, now):
    state = read_state(root) or {}
    timeouts = state.get('statement_timeouts', {}).get('statements', [])[:32]
    timeouts = [row for row in timeouts if 0 <= now - row.get('last_at', 0) < FAMILY_WINDOW]
    candidates = weekly_regressions(samples)
    for row in timeouts:
        shape = normalized_statement(row.get('statement'))
        if shape:
            candidates.append(dict(statement=shape, trigger='statement_timeout', calls=row['count'],
                mean_ms=None, mean_reason='timeout_logs_do_not_measure_completed_execution',
                window=dict(start=now - FAMILY_WINDOW, end=now, units='seconds')))
    holds = [row for row in read_long_holds(root) if 0 <= now - row['ended_at'] < FAMILY_WINDOW]
    for row in holds:
        if row.get('budget') not in (None, 'interactive', 'job', 'report'):
            continue
        _, budget_ms, _ = budget_timeouts(row.get('budget'))
        if row['held_seconds'] > budget_ms / 1000:
            shape = normalized_statement(LOCK_STATEMENT)
            candidates.append(dict(statement=shape, trigger='commit_order_hold', calls=1, mean_ms=None,
                mean_reason='lock_lifetime_is_not_statement_execution_time', hold_seconds=row['held_seconds'],
                budget_seconds=budget_ms / 1000, window=dict(start=row['ended_at'] - row['held_seconds'],
                end=row['ended_at'], units='seconds')))
            timeouts.append(dict(statement=shape, count=1, stack=row['stack']))
    counters = {row['statement']: row for row in snapshot.get('statements', [])}
    grouped = {}
    for candidate in candidates:
        shape = candidate['statement']
        evidence = grouped.setdefault(shape, dict(statement=shape, triggers={}, stack=_stack([
            row for row in timeouts if normalized_statement(row.get('statement')) == shape])))
        evidence['triggers'][candidate['trigger']] = candidate
        counter = counters.get(shape)
        if counter and counter['calls'] > 0:
            evidence['measurement'] = dict(available=True, calls=counter['calls'],
                mean_ms=counter['total_ms'] / counter['calls'], units='milliseconds',
                window=dict(start=min(entry[1] for entry in counter['incarnations']), end=now,
                            basis='since_statement_statistics_reset'),
                source=snapshot['source'])
        else:
            evidence['measurement'] = dict(available=False, calls=candidate['calls'], mean_ms=None,
                units='milliseconds', window=candidate['window'],
                reason=snapshot.get('reason', 'statement_counters_unavailable'))
    return grouped


def retain(service, repo_root, repository_identity, evidence, now):
    """Workspace writer ordering makes the full-shape marker durable and atomic.

    Creation and revisions use IdeaQueue. Once work is claimed/retired, append
    evidence Events instead of changing that work's scope or lifecycle state.

    Every read and the refresh decision use read snapshots; the workspace
    writer lock is taken only to write. A queued Idea gets a new revision only
    for material evidence: a new trigger class or a newly available plan,
    stack or measurement. Other changes append one evidence Event at most every
    REFRESH_SECONDS. Each revision lengthens the Idea's lifecycle and every
    later revision walks all of it under the lock: by 2026-11-25 counter-only
    revisions had grown one lifecycle to 1,206 nodes and holds to 5-20 s.
    """
    graph = service.graph
    key = statement_key(graph, repository_identity, evidence['statement'])
    marker_id = 'slowdown:' + key
    marker = graph.get(marker_id)
    if marker is None:
        with graph.transaction() as tx:
            if tx.get(marker_id) is not None:
                return 'unchanged'
            created = service.idea_queue.queue(_text(evidence), repo_root, CREATOR, ['database', 'slowdown'],
                                               work_revision={'slowdown': evidence}, prior_art=False)
            tx.put_node('Event', dict(kind='database.slowdown_identity', key=key,
                repository_identity=repository_identity, statement=evidence['statement'], idea_id=created['id']),
                {'creator': CREATOR}, node_id=marker_id)
            return 'created'
    idea_id, closed = _current(graph, key, marker.payload['idea_id'])
    if closed:
        # The statement slowed again after its Idea closed as quiet.
        with graph.transaction() as tx:
            if not _current(graph, key, idea_id, conn=tx.conn)[1]:
                return 'unchanged'
            created = service.idea_queue.queue(_text(evidence), repo_root, CREATOR, ['database', 'slowdown'],
                                               work_revision={'slowdown': evidence}, prior_art=False)
            tx.put_node('Event', dict(kind=REOPENED, key=key, idea_id=created['id'], statement=evidence['statement']),
                        {'creator': CREATOR})
        return 'created'
    decision = _refresh(service.idea_queue, graph, key, idea_id, evidence, now)
    if decision is None:
        return 'unchanged'
    prior, head, merged = decision
    try:
        with graph.transaction() as tx:
            # Optimistic check: a concurrent sweep already wrote newer evidence.
            if _latest_evidence(tx.conn, graph, key, after=prior['source_order'] if prior else None):
                return 'unchanged'
            event = tx.put_node('Event', dict(kind='database.slowdown_evidence', key=key, observed_at=now,
                                              evidence=merged), {'creator': CREATOR})
            tx.put_edge(event.id, idea_id, 'derived_from')
            if head is not None:
                _revise(service.idea_queue, head, merged)
    except ServiceError as exc:
        # The head changed after the snapshot; nothing was written. The next
        # sweep reads the new head and tries again.
        if exc.code != 'work.revision_conflict':
            raise
        return 'unchanged'
    return 'refreshed'


def statement_key(graph, repository_identity, statement):
    return hashlib.sha256(json.dumps([str(graph.project), repository_identity, statement],
                                     separators=(',', ':')).encode()).hexdigest()


def _current(graph, key, idea_id, *, conn=None):
    """The statement's current Idea and whether it closed: the newest close or reopen wins."""
    def read(connection):
        return connection.execute("SELECT query_payload AS p FROM graph_nodes WHERE workspace_id=%s "
            "AND project_id=%s AND type='Event' AND query_kind IN (md5(%s),md5(%s)) "
            "AND query_payload->>'key'=%s ORDER BY source_order DESC LIMIT 1",
            (graph.scope.workspace, graph.project, CLOSED, REOPENED, key)).fetchone()
    if conn is not None:
        row = read(conn)
    else:
        with graph.database.read_snapshot(graph.scope) as connection:
            require_project(connection, graph.scope, graph.project)
            row = read(connection)
    if row is None:
        return idea_id, False
    return row['p']['idea_id'], row['p']['kind'] == CLOSED


# Each statement's newest identity, reopen or close Event, with the time of
# its newest evidence. One pass over each kind's index; no lifecycle walks.
QUIET = """
WITH latest AS (
  SELECT DISTINCT ON (key) key, kind, idea_id, at FROM (
    SELECT query_payload->>'key' AS key, query_payload->>'kind' AS kind, query_payload->>'idea_id' AS idea_id,
      source_order, extract(epoch FROM created_at::timestamptz) AS at FROM graph_nodes
    WHERE workspace_id=%s AND project_id=%s AND type='Event' AND query_kind IN (md5(%s),md5(%s),md5(%s))
  ) e ORDER BY key, source_order DESC
), seen AS (
  SELECT query_payload->>'key' AS key, max(extract(epoch FROM created_at::timestamptz)) AS at FROM graph_nodes
  WHERE workspace_id=%s AND project_id=%s AND type='Event' AND query_kind=md5(%s) GROUP BY 1
)
SELECT l.key, l.idea_id, greatest(l.at, coalesce(s.at, 0)) AS last_at FROM latest l
LEFT JOIN seen s ON s.key=l.key WHERE l.kind<>%s ORDER BY last_at
"""


def close_quiet(service, now, observed=(), *, clock=time.monotonic):
    """Retire slowdown Ideas whose statement has not been slow for QUIET_SECONDS.

    ``observed`` holds the keys this sweep saw slow; they stay open. A refusal
    because planning or a Build holds the Idea leaves it for a later pass.
    """
    from .storage.ideas import retire
    graph = service.graph
    with graph.database.read_snapshot(graph.scope) as conn:
        require_project(conn, graph.scope, graph.project)
        rows = conn.execute(QUIET, (graph.scope.workspace, graph.project, IDENTITY, REOPENED, CLOSED,
                                    graph.scope.workspace, graph.project, EVIDENCE, CLOSED)).fetchall()
    result = dict(closed=0, busy=0)
    started = clock()
    for row in rows:
        if (now - float(row['last_at']) < QUIET_SECONDS or result['closed'] + result['busy'] >= CLOSE_LIMIT
                or clock() - started >= CLOSE_SECONDS):
            break
        if row['key'] in observed:
            continue
        reason = (f'No slow observation of this statement for {QUIET_SECONDS // 3600} hours. '
                  'A new Idea opens if it slows again.')
        try:
            with graph.transaction() as tx:
                try:
                    retire(graph, row['idea_id'], reason, actor=CREATOR)
                except ServiceError as exc:
                    if exc.code != 'idea.already_retired':
                        raise
                tx.put_node('Event', dict(kind=CLOSED, key=row['key'], idea_id=row['idea_id'], closed_at=now),
                            {'creator': CREATOR})
        except ServiceError:
            result['busy'] += 1
            continue
        result['closed'] += 1
    return result


def _refresh(queue, graph, key, idea_id, evidence, now):
    """Decide from snapshots: None, or (prior Event row, head to revise or None, merged)."""
    prior = _snapshot_evidence(graph, key)
    head = None
    if prior:
        previous = dict(prior['payload']['evidence'])
    else:
        # Only the first refresh after creation reads the Idea's lifecycle.
        head, _ = queue.resolve_lifecycle(idea_id)
        previous = dict(head.payload.get('work_revision', {}).get('slowdown', {}))
    merged = _merge(previous, evidence)
    material = _material(previous, merged)
    observed = prior['payload'].get('observed_at') if prior else None
    if merged == previous or (not material and isinstance(observed, (int, float))
                              and 0 <= now - observed < REFRESH_SECONDS):
        return None
    if not material:
        return prior, None, merged
    if head is None:
        head, _ = queue.resolve_lifecycle(idea_id)
    return prior, head if head.payload.get('status') == 'queued' else None, merged


def _material(previous, merged):
    if set(merged.get('triggers', {})) - set(previous.get('triggers', {})):
        return True
    return any(merged.get(key, {}).get('available') and not previous.get(key, {}).get('available')
               for key in ('plan', 'stack', 'measurement'))


def _revise(queue, head, merged):
    payload = dict(head.payload)
    payload['work_revision'] = {**dict(payload.get('work_revision', {})), 'slowdown': merged}
    payload['text'] = str(head.payload.get('text', '')).split(_EVIDENCE_HEADING)[0] + _EVIDENCE_HEADING + json.dumps(merged, sort_keys=True, indent=2)
    try:
        queue.append_revision(head.id, expected_digest=head.digest, payload=payload,
                              actor=CREATOR, operation='slowdown_evidence')
    except ServiceError as exc:
        # The evidence Event still records the refresh for a head that is no
        # longer editable.
        if exc.code not in {'queued_idea.retired', 'queued_idea.already_planned', 'idea.planning_active',
                            'work.read_only', 'queued_idea.not_queued'}:
            raise


def _latest_evidence(conn, graph, key, *, after=None):
    """Newest evidence for one key; ``after`` reads only rows newer than that source order.

    The kind/source-order index serves both forms: the newest-first walk
    measured 25 ms over 4,080 Events on 2026-11-25 when no row matched.
    """
    newer, bound = ('AND source_order>%s ', (after,)) if after is not None else ('', ())
    return conn.execute("SELECT source_order,convert_from(payload,'UTF8')::jsonb AS payload FROM graph_nodes "
        "WHERE workspace_id=%s AND project_id=%s AND type='Event' AND query_kind=md5(%s) " + newer +
        "AND query_payload->>'key'=%s ORDER BY source_order DESC LIMIT 1",
        (graph.scope.workspace, graph.project, 'database.slowdown_evidence', *bound, key)).fetchone()


def _snapshot_evidence(graph, key):
    with graph.database.read_snapshot(graph.scope) as conn:
        require_project(conn, graph.scope, graph.project)
        return _latest_evidence(conn, graph, key)


def _merge(previous, current):
    merged = {**previous, **current, 'triggers': {**previous.get('triggers', {}), **current['triggers']}}
    for key in ('plan', 'stack', 'measurement'):
        if not current.get(key, {}).get('available') and previous.get(key, {}).get('available'):
            merged[key] = previous[key]
    return merged


_EVIDENCE_HEADING = '\nDatabase slowdown evidence:\n'


def _text(evidence):
    return ('Investigate database slowdown for this normalized statement. Use the evidence to propose a scoped '
            'performance improvement; this Idea authorizes no query execution or automatic repair. '
            'Commit-order hold evidence identifies the lock lifetime and holder, not the duration of its SELECT.'
            + _EVIDENCE_HEADING + json.dumps(evidence, sort_keys=True, indent=2))


def sweep(service, *, now=None):
    now = time.time() if now is None else now
    graph = service.graph
    slug = os.environ.get('AGENTOS_CORE_RELEASE_REPOSITORY', '')
    if not re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+', slug) or '..' in slug:
        return unavailable('core_repository_scope_unavailable')
    if not hasattr(graph, 'database'):
        return unavailable('native_database_required')
    from .repo_identity import normalize_origin
    repository = normalize_origin('https://github.com/' + slug)
    root = str(Path(service.state_root) / 'core-release-source')
    snapshot = statement_snapshot(graph, now)
    samples = []
    if snapshot.get('available'):
        identity = [graph.database.target_identity, str(graph.scope.workspace), str(graph.scope.principal)]
        try:
            samples = statement_history(service.state_root, identity, snapshot)
        except Exception:
            samples = []
    evidence = observations(service.state_root, snapshot, samples, now)
    result = dict(status='observed', statements=len(evidence), created=0, refreshed=0, unchanged=0, failed=0,
                  statistics=snapshot.get('reason', 'available'))
    items = sorted(evidence.values(), key=lambda item: item['statement'])
    offset = int(now // 60) * MAX_PLANS % len(items) if items else 0
    items = items[offset:] + items[:offset]
    for index, item in enumerate(items[:MAX_IDEAS]):
        item['plan'] = explain(graph, item['statement']) if index < MAX_PLANS else unavailable('sweep_plan_budget')
        try:
            status = retain(service, root, repository, item, now)
            result[status] += 1
        except Exception:
            result['failed'] += 1
    project = str(graph.project)
    if not 0 <= now - _closed_at.get(project, float('-inf')) < CLOSE_INTERVAL:
        _closed_at[project] = now
        observed = {statement_key(graph, repository, item['statement']) for item in items}
        try:
            result['quiet'] = close_quiet(service, now, observed)
        except Exception as exc:
            result['quiet'] = dict(status='degraded', error=type(exc).__name__)
    return result
