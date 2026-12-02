"""Private, read-only portfolio report over current operational state.

This operator command is not a multi-user API or an authorization boundary.
It reads a consistent SQLite snapshot, including WAL, without opening a Graph
writer, running recovery, or decoding unrelated historical node payloads.
"""

from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
import time
from urllib.parse import parse_qs

from .transitions import ACTIVE_STATES, FINAL_STATES, STUCK_STATES
from .usage import normalize_usage_observation
from .repositories import RepositoryError


@contextmanager
def read_snapshot(path: Path, *, seconds: float = 10):
    """Bound a read transaction; never create a missing database or ignore WAL."""
    deadline = time.monotonic() + seconds
    conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True,
                           timeout=min(seconds, 5))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only=ON")
    conn.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
    try:
        conn.execute("BEGIN")
        yield conn
    finally:
        conn.rollback()
        conn.close()


# Only scalar fields cross the database boundary. Do not SELECT n.* or feed
# these rows through Graph._node's recursive payload materialization.
_CURRENT = """
SELECT m.mission_id, COALESCE(w.state, m.state) AS state,
       COALESCE(w.version, 0) AS workflow_version, m.updated_at,
       m.run_id, m.decision_id,
       substr(m.blocked_reason, 1, 512) AS blocked_reason,
       json_extract(n.payload, '$.repository.root') AS repository_root,
       json_extract(n.payload, '$.repository.slug') AS repository_slug,
       substr(json_extract(n.payload, '$.goal'), 1, 256) AS goal,
       n.id IS NOT NULL AS has_mission_node
FROM missions m LEFT JOIN mission_workflow w ON w.mission_id=m.mission_id
LEFT JOIN nodes n ON n.id=m.mission_id AND n.type='Mission'
"""


def _current_query(repository_root):
    where = (" WHERE json_extract(n.payload, '$.repository.root') = ?"
             if repository_root is not None else "")
    params = (repository_root,) if repository_root is not None else ()
    return "WITH current AS (" + _CURRENT + where + ") ", params


def _state_counts(conn, repository_root):
    query, params = _current_query(repository_root)
    return [dict(row) for row in conn.execute(query + """
        SELECT repository_root,state,COUNT(*) AS missions,
               SUM(NOT has_mission_node) AS missing_mission_nodes
        FROM current GROUP BY repository_root,state
        """, params)]


def _section(conn, repository_root, states, limit, *, attention=False):
    query, params = _current_query(repository_root)
    marks = ",".join("?" for _ in states)
    predicate = f"state IN ({marks})"
    params += tuple(sorted(states))
    if attention:
        final_marks = ",".join("?" for _ in FINAL_STATES)
        predicate = (f"({predicate} OR blocked_reason IS NOT NULL "
                     f"AND blocked_reason <> '') AND state NOT IN ({final_marks})")
        params += tuple(sorted(FINAL_STATES))
    count = conn.execute(query + "SELECT COUNT(*) FROM current WHERE " + predicate,
                         params).fetchone()[0]
    rows = conn.execute(query + "SELECT * FROM current WHERE " + predicate +
                        " ORDER BY updated_at DESC,mission_id DESC LIMIT ?",
                        params + (limit,))
    return {"total": count, "items": [dict(row) for row in rows],
            "truncated": count > limit}


def _delivery_rows(conn, since, until, repository_root):
    # A merge state is not proof of a delivery. Require a receipt and an
    # asserted Mission -> Run edge; derived links cannot supply evidence.
    where = (" AND json_extract(m.payload, '$.repository.root') = ?"
             if repository_root is not None else "")
    params = (since, until) + ((repository_root,) if repository_root else ())
    return [dict(row) for row in conn.execute("""
        SELECT DISTINCT r.id AS receipt_id, r.created_at AS recorded_at,
               m.id AS mission_id, run.id AS run_id,
               json_extract(m.payload, '$.repository.root') AS repository_root
        FROM nodes r JOIN nodes run
          ON run.id=json_extract(r.payload, '$.run') AND run.type='Run'
        JOIN edges e ON e.dst=run.id AND e.type='executed_as'
          AND e.kind='asserted'
        JOIN nodes m ON m.id=e.src AND m.type='Mission'
        WHERE r.type='Receipt' AND json_extract(r.payload, '$.effect')='merge'
          AND r.created_at >= ? AND r.created_at <= ?
        """ + where + " ORDER BY r.created_at DESC, r.id DESC", params)]


def _source_position(conn):
    node = conn.execute(
        "SELECT id,chain_hash FROM nodes ORDER BY rowid DESC LIMIT 1"
    ).fetchone()
    edge = conn.execute(
        "SELECT id,chain_hash FROM edges WHERE kind='asserted' "
        "ORDER BY id DESC LIMIT 1").fetchone()
    return {"node_tail": dict(node) if node else None,
            "asserted_edge_tail": dict(edge) if edge else None}


def _cost_summary(conn, since, until, repository_root):
    # Pin the existing (type,id) lookup for each linked usage node. SQLite
    # otherwise chose a historical Event/date scan once per edge on the live
    # dataset, taking seconds to account for only 34 runs.
    where = (" AND json_extract(m.payload, '$.repository.root') = ?"
             if repository_root is not None else "")
    params = (until, since, until) + (
        (repository_root,) if repository_root is not None else ())
    rows = conn.execute("""
        SELECT DISTINCT run.id, (
            SELECT u.payload FROM edges ue
            CROSS JOIN nodes u INDEXED BY nodes_type_id
            WHERE ue.src=run.id AND ue.kind='asserted' AND ue.type='produced'
              AND u.id=ue.dst
              AND u.type='Event' AND json_extract(u.payload,'$.kind')='run.usage'
              AND u.created_at <= ?
            ORDER BY u.created_at DESC,u.id DESC LIMIT 1
        ) AS usage
        FROM nodes run JOIN edges e ON e.dst=run.id
          AND e.type='executed_as' AND e.kind='asserted'
        JOIN nodes m ON m.id=e.src AND m.type='Mission'
        WHERE run.type='Run' AND run.created_at >= ? AND run.created_at <= ?
        """ + where, params)
    total, known, value = 0, 0, 0.0
    for row in rows:
        total += 1
        usage = normalize_usage_observation(json.loads(row["usage"] or "{}"))
        if usage.cost_usd is not None:
            known += 1
            value += usage.cost_usd
    return {"observed_cost_usd": round(value, 6) if known else None,
            "total_cost_usd": round(value, 6) if total and known == total else None,
            "runs": total, "priced_runs": known, "unpriced_runs": total - known,
            "coverage": known / total if total else None,
            "basis": "runs_created_in_window_latest_recorded_usage",
            "normalization": "agentos.usage.normalize_usage_observation"}


def _project_summary(rows, deliveries):
    roots = {row["repository_root"] for row in rows + deliveries}
    projects = []
    for root in sorted(roots, key=lambda value: value or ""):
        selected = [row for row in rows if row["repository_root"] == root]
        landed = [row for row in deliveries if row["repository_root"] == root]
        projects.append({
            "repository_root": root,
            "state_counts": {row["state"]: row["missions"] for row in selected},
            "missions": sum(row["missions"] for row in selected),
            "recorded_merge_missions": len({r["mission_id"] for r in landed}),
            "recorded_merge_receipts": len({r["receipt_id"] for r in landed}),
        })
    return projects


def portfolio_report(path: Path, *, days: int = 7, limit: int = 100,
                     repository_root: str | None = None,
                     now: datetime | None = None) -> dict:
    """Current states plus recent *recorded* merges, not a causal KPI score."""
    from .limit_policy import validate_portfolio
    validate_portfolio(days, limit)
    if repository_root == "":
        raise ValueError("repository_root must not be empty")
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        raise ValueError("now must have a timezone")
    now = now.astimezone(timezone.utc)
    stamp = lambda date: date.isoformat(timespec="milliseconds").replace(
        "+00:00", "Z")
    since, until = stamp(now - timedelta(days=days)), stamp(now)
    started = time.monotonic()
    with read_snapshot(path) as conn:
        position = _source_position(conn)  # pins the snapshot before all reads
        rows = _state_counts(conn, repository_root)
        active = _section(conn, repository_root, ACTIVE_STATES, limit)
        attention = _section(conn, repository_root, STUCK_STATES | {"WAITING"},
                             limit, attention=True)
        deliveries = _delivery_rows(conn, since, until, repository_root)
        cost = _cost_summary(conn, since, until, repository_root)
    return assemble_report(rows, active, attention, deliveries, cost, since=since, until=until,
        position=position, limit=limit, repository_root=repository_root, database=str(path.resolve()),
        elapsed_ms=round((time.monotonic() - started) * 1000, 3))


def assemble_report(rows, active, attention, deliveries, cost, *, since, until, position,
                    limit=100, repository_root=None, database=None, elapsed_ms=0):
    """Shared report contract over scoped scalar facts from either backend."""
    return {
        "schema": "agentos.portfolio.v1",
        "observed_at": until,
        "source": {"database": database, **position,
                   "consistency": "single_read_transaction",
                   "integrity_verified": False},
        "scope": {"repository_root": repository_root,
                  "identity_basis": "legacy_checkout_path",
                  "epochs": "supplied_database_only"},
        "window": {"since": since, "until": until,
                   "basis": "receipt_recorded_at"},
        "projects": _project_summary(rows, deliveries),
        "active": active,
        "attention": attention,
        "delivery": {"receipt_count": len({r["receipt_id"] for r in deliveries}),
                     "mission_count": len({r["mission_id"] for r in deliveries}),
                     "items": deliveries[:limit],
                     "truncated": len(deliveries) > limit},
        "coverage": {"missions": sum(row["missions"] for row in rows),
                     "missing_mission_nodes": sum(
                         row["missing_mission_nodes"] for row in rows)},
        "cost": cost,
        "limitations": [
            "Private operator report; repository filtering is not authorization.",
            "Current state is recorded state, not proof a process is alive.",
            "Attention candidates require inspection; no intervention is taken.",
            "Merge receipts are observations, not independent remote verification.",
            "No capacity, causal impact, or cost-per-delivery inference is made.",
            "Tail references identify history, not mutable operational state.",
        ],
        "elapsed_ms": elapsed_ms,
    }


def http_get(request, service, parsed, _match):
    """Same handler behind the existing browser and bearer identity gates."""
    query = parse_qs(parsed.query, keep_blank_values=True)
    try:
        days = int((query.get("days") or ["7"])[0])
        limit = int((query.get("limit") or ["100"])[0])
        if not 1 <= days <= 365 or not 1 <= limit <= 500:
            raise ValueError("portfolio query bounds")
        root = type(request).route_deps.canonical_repo_root((query.get("repo_root") or [""])[0]) or None
    except (ValueError, RepositoryError):
        return request._send_json({"error": "portfolio_invalid_query",
                                   "detail": "Use days 1..365, limit 1..500, and a valid repository root."}, status=400)
    from .storage.project_graph import ProjectGraph
    if isinstance(service.graph, ProjectGraph):
        from .storage.portfolio_report import resource
        try:
            result = resource(service.graph, days=days, limit=limit,
                              workspace='workspace_id' in query and 'project_id' not in query and root is None)
        except Exception:
            result = {"available": False, "stale": True, "observed_at": None, "value": None,
                      "error": {"code": "portfolio_unavailable", "detail": "The portfolio source could not be read."}}
    else:
        result = resource_snapshot(service.graph.db_path, days=days, limit=limit, repository_root=root)
    request._send_json(result, status=200 if result["available"] else 503)


def resource_snapshot(path: Path, *, days=7, limit=100, repository_root=None):
    """Shared private API envelope; database failure is not an empty portfolio."""
    try:
        report = portfolio_report(path, days=days, limit=limit, repository_root=repository_root)
    except sqlite3.Error:
        return {"available": False, "stale": True, "observed_at": None, "value": None,
                "error": {"code": "portfolio_unavailable", "detail": "The portfolio source could not be read."}}
    report["source"].pop("database", None)
    return {"available": True, "stale": False, "observed_at": report["observed_at"], "value": report, "error": None}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--repository-root")
    parser.add_argument("--days", type=int, default=7)
    parser.add_argument("--limit", type=int, default=100)
    args = parser.parse_args(argv)
    try:
        report = portfolio_report(args.database, days=args.days, limit=args.limit,
                                  repository_root=args.repository_root)
    except (sqlite3.Error, ValueError) as exc:
        parser.exit(1, f"portfolio unavailable: {exc}\n")
    print(json.dumps(report, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
