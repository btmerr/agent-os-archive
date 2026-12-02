"""Bounded native watchdog observations; reminders use recorded project facts."""

from .query_pages import complete_rows
from collections import OrderedDict
import math
import threading

from agentos.graph import _node
from .database import StorageError, require_project
from .delivery_attempts import epoch
from .graph import GraphStore

STATES = ("APPROVED", "RUNNING", "VERIFYING", "REVIEWING", "WAITING")
REMINDER_AGE = 2 * 3600
# Reminder pages by project state. The read decodes every Decision and Receipt
# of the project; it ran on every 5 s worker tick in every project while the
# project changed in fewer than one tick in ten (182,604 horizon and 62,295
# page reads, 2,640 s in 43 h, 2026-10-08).
_REMINDERS, _REMINDERS_LOCK, _REMINDERS_LIMIT = OrderedDict(), threading.Lock(), 64


def observations(service, now):
    if not math.isfinite(now):
        raise ValueError("storage.watchdog_clock_invalid")
    graph = service.graph
    from .sweep_pages import mission_page, read_page, SweepRows
    # The whole observation is one read snapshot: the fence check, the
    # mission rows and the reminders never join the queue of short writers
    # on the workspace commit-order lock (merge composition does not hold
    # it; its gate runs with no transaction open, 2026-09-25).
    shared = not graph.database.transaction_active
    with graph.database.read_snapshot(graph.scope) as conn:
        require_project(conn, graph.scope, graph.project)
        # The watchdog records warnings later, so a reader is refused here,
        # by the access check alone and not by the commit-order lock.
        conn.execute("SELECT agentos.require_access(%s,true)", (graph.project,))
        if epoch(GraphStore(conn, graph.scope, graph.project, project_only=True))["epoch"] != service.registry.epoch:
            raise StorageError("storage.watchdog_worker_fenced")
        page, rows = mission_page(service, 'watchdog-missions', STATES)
        name = f'watchdog-decisions:{service.registry.host}:{service.registry.epoch}'
        # Every fact the reminder read uses (Decision and Receipt nodes,
        # asserted edges, mission rows) is written with a project journal
        # entry. Uncommitted writer state is never cached, and a fenced reader
        # publishes only after its claim revalidates on snapshot exit.
        key = (graph.database.cache_identity, graph.scope, graph.project, name)
        token = _reminder_token(conn, graph) if shared else None
        reminders, entry = _cached(key, token, now), None
        if reminders is None:
            query, parameters, clock = _reminder_query(conn, graph.scope, graph.project, now)
            reminders = _Reminders(read_page(graph, name, query, parameters, time_parameters=(clock,)))
            # A partial page is never reused: its checkpoint is what moves the next read on.
            if token is not None and not reminders.remaining:
                entry = (token, now, _next_eligible(conn, graph, now), reminders)
    if entry is not None:
        with _REMINDERS_LOCK:
            _REMINDERS[key] = entry
            _REMINDERS.move_to_end(key)
            while len(_REMINDERS) > _REMINDERS_LIMIT:
                _REMINDERS.popitem(last=False)
    decisions = [_node(row) for row in reminders.items]
    return SweepRows(page, rows), SweepRows(reminders, [{"decision_id": node.id, "title": node.payload.get("title"),
                   "age_seconds": service._age_seconds(node.created_at, now),
                   "age_label": service._age_label(service._age_seconds(node.created_at, now))}
                  for node in decisions])


class _Reminders:
    """A reminder page; a finished page reused at the same project state stays finished."""

    def __init__(self, page):
        self.page, self.finished = page, False
        self.items, self.remaining = page.items, page.remaining

    def finish(self):
        # A finish that wrote a checkpoint changed the project token, so this
        # page is reused only after a finish that wrote nothing; repeating it
        # would compare the same checkpoint and again write nothing.
        if self.finished:
            return True
        result = self.page.finish()
        self.finished = result is True
        return result


def _cached(key, token, now):
    """The prior page when no project fact changed and no Decision came of age."""
    if token is None:
        return None
    with _REMINDERS_LOCK:
        entry = _REMINDERS.get(key)
    if entry is None:
        return None
    prior_token, prior_now, eligible_at, reminders = entry
    if prior_token != token or now < prior_now:
        return None
    # The margin keeps a microsecond rounding difference on the conservative side.
    if eligible_at is not None and eligible_at <= now + 0.001:
        return None
    return reminders


def _reminder_token(conn, graph):
    """The state of exactly the facts the reminder read uses.

    The project journal moved on every write, and an idle project writes
    product readings, grooming evidence and recorded conditions about every
    36 s, so the 0.25-0.9 s reminder read ran every 20 s (1,840 s of database
    time in 20 hours, 2026-11-26). Decisions and merge Receipts are counted
    (an id written by another process can sort below the newest); edge ids
    follow commit order; any Mission row change moves its version, update
    time, source position or visibility. Without stored query documents the
    read decodes every Receipt, so the journal position stands in as before.
    """
    from .query_documents import available
    bound = (graph.scope.workspace, graph.project)
    if not available(conn, graph.scope, graph.project, 'Receipt'):
        row = conn.execute("SELECT max(position) AS position FROM journal WHERE workspace_id=%s AND project_id=%s",
                           bound).fetchone()
        return ('journal', row['position'])
    row = conn.execute(
        "SELECT (SELECT count(*) FROM graph_nodes WHERE workspace_id=%s AND project_id=%s AND type='Decision') AS d,"
        "(SELECT count(*) FROM graph_nodes WHERE workspace_id=%s AND project_id=%s AND type='Receipt' "
        "AND query_effect=md5('merge')) AS r,"
        "(SELECT max(id) FROM graph_edges WHERE workspace_id=%s AND project_id=%s) AS e,"
        "(SELECT ARRAY[count(*)::text,coalesce(sum(version),0)::text,coalesce(max(updated_at)::text,''),"
        "coalesce(max(source_position),0)::text,(count(*) FILTER (WHERE graph_present))::text] "
        "FROM missions WHERE workspace_id=%s AND project_id=%s) AS m", bound * 4).fetchone()
    return ('facts', row['d'], row['r'], row['e'], tuple(row['m']))


def _next_eligible(conn, graph, now):
    """When the first Decision still too young for a reminder comes of age."""
    row = conn.execute("SELECT extract(epoch FROM min(created_at::timestamptz)) AS at FROM graph_nodes "
        "WHERE workspace_id=%s AND project_id=%s AND type='Decision' AND created_at::timestamptz>to_timestamp(%s)",
        (graph.scope.workspace, graph.project, now - REMINDER_AGE)).fetchone()
    return None if row["at"] is None else float(row["at"]) + REMINDER_AGE


def _reminder_query(conn, scope, project, now):
    # Filter closed history and non-actionable records before applying the cap.
    # External PR observation/settlement belongs to the existing delivery sweep;
    # this read never contacts GitHub or withdraws an owner card.
    # Materialize project facts once: a correlated receipt scan otherwise
    # decodes the full history again for each candidate/mission combination.
    # The answered/superseded set is a hashed subquery, not a correlated
    # anti-join: without table statistics the planner walked every answered
    # edge (and its row-security node checks) once per candidate, 2.7 s on
    # 2,000 decisions and past the 5 s statement budget under deploy-gate
    # load (candidates 3edc61af and 36e8b8a3, 2026-09-14). The merged runs
    # are a hashed set for the same reason: as a LEFT JOIN the planner looped
    # over all 1,044 merged runs for each of 4,277 decided Missions, 911 of
    # the read's 1,221 ms on the live core (2026-11-27).
    from .query_documents import available
    indexed = all(available(conn, scope, project, node_type) for node_type in ("Receipt", "Decision"))
    if indexed:
        return _indexed_reminder_query(scope, project, now)
    document = "query_payload" if indexed else "convert_from(payload,'UTF8')::jsonb"
    receipt_narrowing = "AND query_effect=md5('merge') " if indexed else ""
    query = f"""
        WITH merged_runs AS MATERIALIZED (
            SELECT DISTINCT {document}->>'run' AS run_id
            FROM graph_nodes WHERE workspace_id=%s AND project_id=%s AND type='Receipt'
              {receipt_narrowing}AND {document}->>'effect'='merge'
        ), closed_targets AS MATERIALIZED (
            SELECT target.src AS decision_id,
              bool_or(m.state IN ('MERGED','CANCELLED','DRAFT_READY','FAILED')) AS approval_closed,
              bool_or(m.state='MERGED' OR m.run_id IN (SELECT run_id FROM merged_runs)) AS merge_closed
            FROM graph_edges target JOIN missions m ON m.workspace_id=target.workspace_id
              AND m.project_id=target.project_id AND m.id=target.dst
            WHERE target.workspace_id=%s AND target.project_id=%s
              AND target.type='decides' AND target.kind='asserted'
            GROUP BY target.src
        ), candidates AS MATERIALIZED (
            SELECT n.*,{("n.query_payload" if indexed else "convert_from(n.payload,'UTF8')::jsonb")} AS data FROM graph_nodes n
            WHERE n.workspace_id=%s AND n.project_id=%s AND n.type='Decision'
              AND n.created_at::timestamptz<=to_timestamp(%s)
              AND n.id NOT IN (SELECT e.dst FROM graph_edges e WHERE e.workspace_id=%s
                AND e.project_id=%s AND e.kind='asserted'
                AND e.type IN ('answers','supersedes'))
        )
        SELECT d.* FROM candidates d LEFT JOIN closed_targets closed ON closed.decision_id=d.id
        WHERE coalesce(d.data->>'kind','')<>'ceiling_amendment'
          AND EXISTS (SELECT 1 FROM jsonb_array_elements(CASE WHEN jsonb_typeof(d.data->'options')='array'
            THEN d.data->'options' ELSE '[]'::jsonb END) o
            WHERE jsonb_typeof(o)='string' AND btrim(o#>>'{{}}')<>'')
          AND NOT (d.data->'options' ? 'approve' AND coalesce(closed.approval_closed,false))
          AND NOT ((coalesce(d.data->>'kind','')='auto_merge_blocked'
                    OR coalesce(d.data->>'title','') LIKE 'Auto-merge blocked%%')
                   AND coalesce(closed.merge_closed,false))
        ORDER BY d.created_at,d.id
        """
    return query, (scope.workspace, project, scope.workspace, project, scope.workspace, project,
                   now - REMINDER_AGE, scope.workspace, project), 6


#: The reminder's open-decision filters, shared by both reads.
_ACTIONABLE = """
        WHERE coalesce(d.data->>'kind','')<>'ceiling_amendment'
          AND EXISTS (SELECT 1 FROM jsonb_array_elements(CASE WHEN jsonb_typeof(d.data->'options')='array'
            THEN d.data->'options' ELSE '[]'::jsonb END) o
            WHERE jsonb_typeof(o)='string' AND btrim(o#>>'{}')<>'')
          AND NOT (d.data->'options' ? 'approve' AND coalesce(closed.approval_closed,false))
          AND NOT ((coalesce(d.data->>'kind','')='auto_merge_blocked'
                    OR coalesce(d.data->>'title','') LIKE 'Auto-merge blocked%%')
                   AND coalesce(closed.merge_closed,false))
        ORDER BY d.created_at,d.id
"""


def _indexed_reminder_query(scope, project, now):
    """Open Decisions first, then only their own Missions and merge receipts.

    The project-wide read aggregated every decides edge, every Mission and
    every merge receipt on each tick (8.4 M plan cost at production scale,
    2026-11-27), though nearly every Decision is answered. Here each Decision
    checks its own answer and supersede edges, and only the open ones look up
    their Missions and, through the receipt run index, a merge. OFFSET 0 keeps
    each check a per-row index lookup instead of an anti-join over all edges.
    The receipt's run is read behind that fence and compared as plain text,
    as tests/test_sql_cost_patterns.py requires.
    """
    query = """
        SELECT d.* FROM (
            SELECT n.*,n.query_payload AS data FROM graph_nodes n
            WHERE n.workspace_id=%s AND n.project_id=%s AND n.type='Decision'
              AND n.created_at::timestamptz<=to_timestamp(%s)
              AND NOT EXISTS (SELECT 1 FROM graph_edges e WHERE e.workspace_id=%s AND e.dst=n.id
                AND e.project_id=%s AND e.kind='asserted' AND e.type IN ('answers','supersedes') OFFSET 0)
            OFFSET 0
        ) d CROSS JOIN LATERAL (
            SELECT bool_or(m.state IN ('MERGED','CANCELLED','DRAFT_READY','FAILED')) AS approval_closed,
              bool_or(m.state='MERGED' OR EXISTS (SELECT 1 FROM (
                SELECT r.query_payload->>'run' AS receipt_run, r.query_payload->>'effect' AS effect
                FROM graph_nodes r
                WHERE r.workspace_id=m.workspace_id AND r.project_id=m.project_id AND r.type='Receipt'
                  AND r.query_run=md5(m.run_id) AND r.query_effect=md5('merge') OFFSET 0) merged
                WHERE merged.receipt_run=m.run_id AND merged.effect='merge'))
                AS merge_closed
            FROM graph_edges target JOIN missions m ON m.workspace_id=target.workspace_id
              AND m.project_id=target.project_id AND m.id=target.dst
            WHERE target.workspace_id=%s AND target.src=d.id AND target.project_id=%s
              AND target.type='decides' AND target.kind='asserted'
        ) closed""" + _ACTIONABLE
    return query, (scope.workspace, project, now - REMINDER_AGE, scope.workspace, project,
                   scope.workspace, project), 2


def reminder_nodes(conn, scope, project, now):
    query, parameters, _ = _reminder_query(conn, scope, project, now)
    return [_node(row) for row in complete_rows(conn, query, parameters)]
