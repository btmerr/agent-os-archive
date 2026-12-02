"""Native portfolio facts: current state and indexed evidence in the window."""

from datetime import datetime, timedelta, timezone
import json
import time

from agentos.portfolio import assemble_report
from agentos.transitions import ACTIVE_STATES, FINAL_STATES, STUCK_STATES
from agentos.usage import normalize_usage_observation
from .database import StorageError, require_project
from .query_documents import available


CURRENT = """
SELECT m.id AS mission_id,m.state,m.version AS workflow_version,m.updated_at,m.run_id,
 (SELECT convert_from(j.body,'UTF8')::jsonb #>> '{payload,navigation,decision_id}'
  FROM journal j WHERE j.workspace_id=m.workspace_id AND j.stream='mission:' || m.id
  AND j.kind IN ('mission.created','mission.baseline') ORDER BY j.position LIMIT 1) AS decision_id,
 left(m.blocked_reason,512) AS blocked_reason,n.query_payload #>> '{repository,root}' AS repository_root,
 n.query_payload #>> '{repository,slug}' AS repository_slug,left(n.query_payload->>'goal',256) AS goal,
 (n.id IS NOT NULL)::int AS has_mission_node
FROM missions m LEFT JOIN graph_nodes n ON n.workspace_id=m.workspace_id AND n.project_id=m.project_id
 AND n.id=m.id AND n.type='Mission' WHERE m.workspace_id=%s AND m.project_id=ANY(%s::uuid[])
"""


def _section(conn, scope, states, limit, *, attention=False):
    where = 'state=ANY(%s)'
    params = (*scope, sorted(states))
    if attention:
        where = "(state=ANY(%s) OR coalesce(blocked_reason,'')<>'') AND NOT state=ANY(%s)"
        params += (sorted(FINAL_STATES),)
    prefix = 'WITH current AS (' + CURRENT + ') '
    count = conn.execute(prefix + 'SELECT count(*) AS n FROM current WHERE ' + where, params).fetchone()['n']
    items = conn.execute(prefix + 'SELECT * FROM current WHERE ' + where +
        ' ORDER BY updated_at DESC,mission_id DESC LIMIT %s', (*params, limit)).fetchall()
    # JSON-safe rows: timestamptz values become the same text the export writes.
    items = [{key: value.isoformat() if hasattr(value, 'isoformat') else value for key, value in row.items()}
             for row in items]
    return dict(total=count, items=items, truncated=count > limit)


def _deliveries(conn, scope, since, until):
    # Start in the indexed receipt/time range; only asserted lineage counts.
    # The run id is read out first behind an OFFSET 0 fence. Under row
    # security a JSON operator is not leakproof, so joining run.id to it
    # directly ran after every Run's policy check: 513 merges walked all
    # Runs each, 105 s as the runtime role, against 161 ms (core, 2026-11-26).
    return conn.execute("SELECT DISTINCT r.id AS receipt_id,r.created_at AS recorded_at,"
        "m.id AS mission_id,run.id AS run_id,m.query_payload #>> '{repository,root}' AS repository_root "
        "FROM (SELECT id,created_at,workspace_id,project_id,query_payload->>'run' AS run_ref FROM graph_nodes "
        "WHERE workspace_id=%s AND project_id=ANY(%s::uuid[]) AND type='Receipt' AND query_effect=md5('merge') "
        "AND query_payload->>'effect'='merge' AND created_at>=%s AND created_at<=%s OFFSET 0) r "
        "JOIN graph_nodes run ON run.workspace_id=r.workspace_id "
        "AND run.project_id=r.project_id AND run.id=r.run_ref AND run.type='Run' "
        "JOIN graph_edges e ON e.workspace_id=run.workspace_id AND e.project_id=run.project_id "
        "AND e.dst=run.id AND e.type='executed_as' AND e.kind='asserted' "
        "JOIN graph_nodes m ON m.workspace_id=e.workspace_id AND m.project_id=e.project_id "
        "AND m.id=e.src AND m.type='Mission' ORDER BY r.created_at DESC,r.id DESC",
        (*scope, since, until)).fetchall()


def _cost(conn, scope, since, until):
    rows = conn.execute("WITH runs AS MATERIALIZED (SELECT n.id,n.workspace_id,n.project_id FROM graph_nodes n "
        "WHERE n.workspace_id=%s AND n.project_id=ANY(%s::uuid[]) AND n.type='Run' "
        "AND n.created_at>=%s AND n.created_at<=%s AND EXISTS (SELECT 1 FROM graph_edges e "
        "JOIN graph_nodes m ON m.workspace_id=e.workspace_id AND m.project_id=e.project_id "
        "AND m.id=e.src AND m.type='Mission' WHERE e.workspace_id=n.workspace_id "
        "AND e.project_id=n.project_id AND e.dst=n.id AND e.type='executed_as' AND e.kind='asserted')) "
        "SELECT (SELECT u.payload FROM graph_edges e JOIN graph_nodes u ON u.workspace_id=e.workspace_id "
        "AND u.project_id=e.project_id AND u.id=e.dst WHERE e.workspace_id=r.workspace_id "
        "AND e.project_id=r.project_id AND e.src=r.id AND e.type='produced' AND e.kind='asserted' "
        "AND u.type='Event' AND u.query_kind=md5('run.usage') AND u.query_payload->>'kind'='run.usage' "
        "AND u.created_at<=%s ORDER BY u.created_at DESC,u.id DESC LIMIT 1) AS usage FROM runs r",
        (*scope, since, until, until))
    total, known, value = 0, 0, 0.0
    for row in rows:
        total += 1
        record = normalize_usage_observation(json.loads(row['usage']) if row['usage'] else {})
        if record.cost_usd is not None:
            known += 1
            value += record.cost_usd
    return dict(observed_cost_usd=round(value, 6) if known else None,
        total_cost_usd=round(value, 6) if total and known == total else None,
        runs=total, priced_runs=known, unpriced_runs=total-known, coverage=known/total if total else None,
        basis='runs_created_in_window_latest_recorded_usage', normalization='agentos.usage.normalize_usage_observation')


from .database import budgeted


@budgeted('report')
def resource(graph, *, days=7, limit=100, workspace=False):
    from agentos.limit_policy import validate_portfolio
    validate_portfolio(days, limit)
    started = time.monotonic()
    now = datetime.now(timezone.utc)
    stamp = lambda value: value.isoformat(timespec='milliseconds').replace('+00:00', 'Z')
    since, until = stamp(now-timedelta(days=days)), stamp(now)
    with graph.database.transaction(graph.scope, snapshot=True) as conn:
        require_project(conn, graph.scope, graph.project)
        projects = ([str(row['id']) for row in conn.execute('SELECT id FROM projects WHERE workspace_id=%s ORDER BY id',
            (graph.scope.workspace,))] if workspace else [str(graph.project)])
        for project in projects:
            require_project(conn, graph.scope, project)
            for node_type in ('Mission', 'Run', 'Receipt', 'Event'):
                if not available(conn, graph.scope, project, node_type):
                    raise StorageError('storage.report_query_document_unavailable')
        scope = (graph.scope.workspace, projects)
        position = conn.execute('SELECT position FROM journal_heads WHERE workspace_id=%s',
            (graph.scope.workspace,)).fetchone()['position']
        rows = conn.execute('WITH current AS (' + CURRENT + ') SELECT repository_root,state,count(*) AS missions,'
            'sum(1-has_mission_node) AS missing_mission_nodes FROM current GROUP BY repository_root,state', scope).fetchall()
        active = _section(conn, scope, ACTIVE_STATES, limit)
        attention = _section(conn, scope, STUCK_STATES | {'WAITING'}, limit, attention=True)
        deliveries, cost = _deliveries(conn, scope, since, until), _cost(conn, scope, since, until)
    report = assemble_report(rows, active, attention, deliveries, cost, since=since, until=until,
        position={}, limit=limit, elapsed_ms=round((time.monotonic()-started)*1000, 3))
    report['source'] = dict(backend='postgresql', consistency='single_native_snapshot',
        source_position=position, applied_position=position, lag=0, integrity_verified=False)
    report['scope'] = dict(workspace_id=str(graph.scope.workspace), project_ids=projects,
        identity_basis='project_membership', epochs='current_native_history')
    report['coverage']['projects'] = len(projects)
    report['limitations'][0] = 'Includes only projects readable by the authenticated principal.'
    return dict(available=True, stale=False, observed_at=until, value=report, error=None)
