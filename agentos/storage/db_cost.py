"""Database cost: pg_stat_statements snapshots, per-hour rates, and a daily check.

pg_stat_statements counts every statement since its last reset. A raw total
from a 43-hour window and one from a 6-hour window are not comparable, so all
comparisons here use per-hour rates. A snapshot keeps the window start
(``stats_reset``) and end (``captured_at``), the totals, and the top
statements by total time, calls and rows. The saved file format is the one
of the 2026-10-08 baseline: ``captured_at``, ``stats_reset``, ``top`` (each
row ``queryid``, ``calls``, ``total_ms``, ``rows``, ``query``), plus an
optional ``totals`` object. A file without ``totals`` uses the sum of its top
rows.

The daily check runs from the server housekeeping tick. Once per UTC day it
reads only ``pg_stat_statements`` and raises one operator-attention card that
names the top offender when a ``database.cost.*`` threshold is crossed. A
missing extension or a failed read is a reported status, never an error.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import tempfile
import time

TOP_LIMIT = 60
QUERY_TEXT_LIMIT = 400
STATE_FILENAME = "db-cost.json"
CONDITION_PREFIX = "database_cost"
#: A share crossing counts only when the top statement itself uses at least
#: this much execution time per hour; one statement dominating an idle
#: database is not a cost problem.
SHARE_FLOOR_SECONDS_PER_HOUR = 30.0
#: A window shorter than this gives noisy rates; the check waits for more.
MINIMUM_WINDOW_HOURS = 1.0
THRESHOLD_KEYS = {
    "calls_per_hour": "database.cost.calls_per_hour",
    "exec_seconds_per_hour": "database.cost.exec_seconds_per_hour",
    "top_share_percent": "database.cost.top_statement_share_percent",
}
_log = logging.getLogger(__name__)

_PRESENT = ("SELECT to_regclass('public.pg_stat_statements') IS NOT NULL AS present, "
            "to_regclass('public.pg_stat_statements_info') IS NOT NULL AS info")
_DATABASE = "dbid=(SELECT oid FROM pg_database WHERE datname=current_database())"
_TOTALS = ("SELECT count(*) AS statements, coalesce(sum(calls),0)::bigint AS calls, "
           "coalesce(sum(total_exec_time),0)::float8 AS total_ms, coalesce(sum(rows),0)::bigint AS rows "
           "FROM public.pg_stat_statements WHERE " + _DATABASE)
_TOP = ("WITH s AS (SELECT queryid, sum(calls)::bigint AS calls, sum(total_exec_time)::float8 AS total_ms, "
        "sum(rows)::bigint AS rows, left(min(query), %s) AS query FROM public.pg_stat_statements "
        "WHERE " + _DATABASE + " GROUP BY queryid), "
        "ranked AS (SELECT *, row_number() OVER (ORDER BY total_ms DESC) AS by_time, "
        "row_number() OVER (ORDER BY calls DESC) AS by_calls, "
        "row_number() OVER (ORDER BY rows DESC) AS by_rows FROM s) "
        "SELECT coalesce(queryid::text,'hidden') AS queryid, calls, total_ms, rows, query FROM ranked "
        "WHERE by_time<=%s OR by_calls<=%s OR by_rows<=%s ORDER BY total_ms DESC")


def _value(row, key, index):
    return row[key] if isinstance(row, dict) else row[index]


def _clock_text(now: float | None = None) -> str:
    moment = datetime.fromtimestamp(time.time() if now is None else now).astimezone()
    return moment.strftime("%Y-%m-%dT%H:%M:%S%z")


def read_snapshot(conn, *, limit: int = TOP_LIMIT, now: float | None = None) -> dict | None:
    """The current snapshot, or None when pg_stat_statements is not installed.

    Read-only. ``top`` holds the union of the first ``limit`` statements by
    total time, by calls and by rows, ordered by total time.
    """
    presence = conn.execute(_PRESENT).fetchone()
    if not _value(presence, "present", 0):
        return None
    reset = None
    if _value(presence, "info", 1):
        row = conn.execute("SELECT stats_reset FROM public.pg_stat_statements_info").fetchone()
        reset = _value(row, "stats_reset", 0) if row else None
    totals = conn.execute(_TOTALS).fetchone()
    rows = conn.execute(_TOP, (QUERY_TEXT_LIMIT, limit, limit, limit)).fetchall()
    return {
        "captured_at": _clock_text(now),
        "stats_reset": str(reset) if reset is not None else None,
        "totals": {"statements": int(_value(totals, "statements", 0)), "calls": int(_value(totals, "calls", 1)),
                   "total_ms": round(float(_value(totals, "total_ms", 2)), 1),
                   "rows": int(_value(totals, "rows", 3))},
        "top": [{"queryid": str(_value(row, "queryid", 0)), "calls": int(_value(row, "calls", 1)),
                 "total_ms": round(float(_value(row, "total_ms", 2)), 1), "rows": int(_value(row, "rows", 3)),
                 "query": " ".join(str(_value(row, "query", 4) or "").split())} for row in rows],
    }


def parse_time(text) -> datetime:
    value = datetime.fromisoformat(str(text).strip())
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def totals_of(snapshot: dict, *, from_top: bool = False) -> dict:
    totals = snapshot.get("totals")
    if isinstance(totals, dict) and not from_top:
        return {key: float(totals.get(key) or 0) for key in ("calls", "total_ms", "rows")}
    return {key: float(sum(row.get(key) or 0 for row in snapshot.get("top") or ())) for key in ("calls", "total_ms", "rows")}


def _per_hour(values: dict, hours: float) -> dict:
    return {"calls_per_hour": values["calls"] / hours, "exec_seconds_per_hour": values["total_ms"] / 1000 / hours,
            "rows_per_hour": values["rows"] / hours}


def rates(snapshot: dict, since: dict | None = None) -> dict:
    """Per-hour rates over one window.

    Without ``since`` the window is the snapshot's own: ``stats_reset`` to
    ``captured_at``. With ``since`` (an earlier snapshot of the same reset)
    the window is the interval between the two, using the differences. A
    statement absent from ``since`` counts from zero there (an upper bound,
    marked ``entered_top``); a statement whose counters went down was
    evicted and re-added, so its own counters are used (``readded``).
    """
    end = parse_time(snapshot["captured_at"])
    interval = since is not None
    if interval:
        if since.get("stats_reset") != snapshot.get("stats_reset"):
            raise ValueError("snapshots have different stats_reset; compare each over its own window")
        start = parse_time(since["captured_at"])
    else:
        if not snapshot.get("stats_reset"):
            raise ValueError("snapshot has no stats_reset; its window is unknown")
        start = parse_time(snapshot["stats_reset"])
    hours = (end - start).total_seconds() / 3600
    if hours <= 0:
        raise ValueError("the window must end after it starts")
    # Totals of a snapshot without them are the sum of its top rows. Two top
    # lists can differ in membership, so an interval on that basis sums only
    # the statements present in both (below), never the raw difference.
    from_top = not isinstance(snapshot.get("totals"), dict) or (interval and not isinstance(since.get("totals"), dict))
    totals = totals_of(snapshot, from_top=from_top)
    earlier = {row["queryid"]: row for row in (since or {}).get("top") or ()}
    if interval:
        before = totals_of(since, from_top=from_top)
        totals = {key: max(0.0, totals[key] - before[key]) for key in totals}
    shared = dict.fromkeys(("calls", "total_ms", "rows"), 0.0)
    statements = []
    for row in snapshot.get("top") or ():
        values = {key: float(row.get(key) or 0) for key in ("calls", "total_ms", "rows")}
        marks = {}
        if interval:
            prior = earlier.get(row["queryid"])
            if prior is None:
                marks["entered_top"] = True
            elif float(prior.get("calls") or 0) > values["calls"]:
                marks["readded"] = True
            else:
                values = {key: values[key] - float(prior.get(key) or 0) for key in values}
        if not marks:
            shared = {key: shared[key] + values[key] for key in shared}
        statements.append({"queryid": row["queryid"], "query": row.get("query") or "",
                           **_per_hour(values, hours), **marks})
    total_rates = _per_hour(shared if interval and from_top else totals, hours)
    for item in statements:
        item["share"] = (item["exec_seconds_per_hour"] / total_rates["exec_seconds_per_hour"]
                         if total_rates["exec_seconds_per_hour"] else 0.0)
    statements.sort(key=lambda item: item["exec_seconds_per_hour"], reverse=True)
    return {"window": {"start": start.isoformat(), "end": end.isoformat(), "hours": hours,
                       "basis": "interval" if interval else "since_reset",
                       "totals_from_top": from_top},
            "totals": total_rates, "statements": statements}


def compare(before: dict, after: dict) -> tuple[dict, dict]:
    """Rates for a before/after pair that are honest across different windows.

    With one shared reset, "before" is the first snapshot's own window and
    "after" is the interval between the two. After a reset, each snapshot is
    measured over its own window.
    """
    if before.get("stats_reset") and before.get("stats_reset") == after.get("stats_reset"):
        return rates(before), rates(after, since=before)
    return rates(before), rates(after)


def thresholds() -> dict:
    from agentos import policy
    return {name: float(policy.get_int(key)) for name, key in THRESHOLD_KEYS.items()}


def crossings(measured: dict, limits: dict) -> list[str]:
    """The names of the thresholds the measured rates cross."""
    crossed = []
    totals = measured["totals"]
    if totals["calls_per_hour"] > limits["calls_per_hour"]:
        crossed.append("calls_per_hour")
    if totals["exec_seconds_per_hour"] > limits["exec_seconds_per_hour"]:
        crossed.append("exec_seconds_per_hour")
    top = measured["statements"][0] if measured["statements"] else None
    if (top is not None and top["exec_seconds_per_hour"] >= SHARE_FLOOR_SECONDS_PER_HOUR
            and top["share"] * 100 > limits["top_share_percent"]):
        crossed.append("top_share_percent")
    return crossed


def describe(measured: dict, limits: dict, crossed: list[str]) -> str:
    totals, window = measured["totals"], measured["window"]
    top = measured["statements"][0] if measured["statements"] else None
    parts = [f"Over the last {window['hours']:.1f} h the database ran "
             f"{totals['calls_per_hour']:,.0f} statements per hour (threshold {limits['calls_per_hour']:,.0f}) "
             f"and {totals['exec_seconds_per_hour']:,.0f} s of execution per hour "
             f"(threshold {limits['exec_seconds_per_hour']:,.0f})."]
    if top is not None:
        parts.append(f"The largest statement used {top['share'] * 100:.0f}% of execution time "
                     f"(threshold {limits['top_share_percent']:.0f}%): {top['exec_seconds_per_hour']:,.0f} s and "
                     f"{top['calls_per_hour']:,.0f} calls per hour. Query {top['queryid']}: \"{top['query'][:200]}\".")
    parts.append("Crossed: " + ", ".join(THRESHOLD_KEYS[name] for name in crossed) + ".")
    parts.append("Run tools/db_cost_report.py for the full list; docs/OPERATIONS.md \"Database cost\".")
    return " ".join(parts)


def _load_state(path: Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _save_state(path: Path, state: dict, result: dict | None = None) -> None:
    """Persist the day marker and, when given, the result the day produced.

    Without ``last_result`` an unavailable or degraded day left only a day
    marker behind, so a check that never measured anything read exactly like
    a clear one (the monitor registry audit, 2026-10-12)."""
    if result is not None:
        state["last_result"] = {key: result[key] for key in ("status", "reason", "error", "crossed")
                                if key in result}
    descriptor, staged = tempfile.mkstemp(prefix=".db-cost-", suffix=".json", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(state, stream, indent=1, sort_keys=True)
        os.replace(staged, path)
    except BaseException:
        Path(staged).unlink(missing_ok=True)
        raise


DOCTOR_TOP = 10
DOCTOR_QUERY_PREFIX = 120


def top_statements(graph) -> dict:
    """The doctor's ten statements by total execution time; never fails the doctor.

    Unavailable (with the reason) when the graph is not PostgreSQL, the
    extension is not installed, or its library is not preloaded.
    """
    database = getattr(graph, "database", None)
    if database is None:
        return {"status": "unavailable", "reason": "not a PostgreSQL graph"}
    try:
        with database.read_snapshot(graph.scope) as conn:
            snapshot = read_snapshot(conn, limit=DOCTOR_TOP)
    except Exception as exc:  # the doctor reports the reason instead of failing
        return {"status": "unavailable", "reason": type(exc).__name__}
    if snapshot is None:
        return {"status": "unavailable", "reason": "pg_stat_statements is not installed"}
    return {"status": "available", "stats_reset": snapshot["stats_reset"], "statements": [
        {"calls": row["calls"], "total_ms": row["total_ms"],
         "mean_ms": round(row["total_ms"] / row["calls"], 2) if row["calls"] else None,
         "query": row["query"][:DOCTOR_QUERY_PREFIX]} for row in snapshot["top"][:DOCTOR_TOP]]}


def _native(service) -> bool:
    graph = getattr(service, "graph", None)
    return getattr(graph, "database", None) is not None and getattr(graph, "scope", None) is not None


def service_snapshot(service) -> dict | None:
    """Read the snapshot through the service's own database connection."""
    graph = service.graph
    with graph.database.read_snapshot(graph.scope) as conn:
        return read_snapshot(conn)


def daily_check(service, *, now: float | None = None, read=None, limits=None) -> dict | None:
    """Once per UTC day: compare per-hour rates with the thresholds and page.

    Returns None when today's check already ran, or when the service has no
    state root or no PostgreSQL database (the legacy graph); else a status
    dict. One card is open at a time; its condition names the UTC day, so a
    new crossing after a clear pages again.
    """
    state_root = getattr(service, "state_root", None)
    if read is None:
        if not _native(service):
            return None
        read = service_snapshot
    if not isinstance(state_root, (str, Path)):
        return None
    now = time.time() if now is None else float(now)
    day = time.strftime("%Y-%m-%d", time.gmtime(now))
    path = Path(state_root) / STATE_FILENAME
    state = _load_state(path)
    if state.get("checked_day") == day:
        return None
    state["checked_day"] = day
    state["checked_at"] = now
    try:
        snapshot = read(service)
    except Exception as exc:  # the housekeeping tick must outlive any read failure
        result = {"status": "degraded", "error": f"{type(exc).__name__}: {exc}"[:200]}
        _log.warning("database cost check degraded: %s", result["error"])
        _save_state(path, state, result)
        return result
    if snapshot is None:
        result = {"status": "unavailable", "reason": "pg_stat_statements is not installed"}
        _save_state(path, state, result)
        return result
    snapshot["captured_at"] = _clock_text(now)
    previous = state.get("snapshot")
    try:
        if (isinstance(previous, dict) and previous.get("stats_reset") == snapshot.get("stats_reset")
                and (parse_time(snapshot["captured_at"]) - parse_time(previous["captured_at"])).total_seconds()
                >= MINIMUM_WINDOW_HOURS * 3600):
            measured = rates(snapshot, since=previous)
        else:
            measured = rates(snapshot)
    except (ValueError, KeyError, TypeError) as exc:
        state["snapshot"] = snapshot
        result = {"status": "unmeasured", "reason": str(exc)[:200]}
        _save_state(path, state, result)
        return result
    state["snapshot"] = snapshot
    if measured["window"]["hours"] < MINIMUM_WINDOW_HOURS:
        result = {"status": "unmeasured", "reason": "the statistics window is shorter than one hour"}
        _save_state(path, state, result)
        return result
    limits = thresholds() if limits is None else limits
    crossed = crossings(measured, limits)
    from agentos.system_health import page_condition
    open_condition = state.get("open_condition")
    result = {"status": "clear", "crossed": crossed, "window_hours": measured["window"]["hours"],
              "totals": measured["totals"]}
    if crossed:
        condition = f"{CONDITION_PREFIX}.{day}"
        if open_condition and open_condition != condition:
            page_condition(service, open_condition, cleared=True)
        top = measured["statements"][0]["queryid"] if measured["statements"] else None
        result.update(status="paged", condition=condition, top_queryid=top,
                      page=page_condition(service, condition, source="database-cost",
                                          title=f"Database cost over threshold ({day} UTC)",
                                          message=describe(measured, limits, crossed)))
        state["open_condition"] = condition
    elif open_condition:
        result["withdrawn"] = page_condition(service, open_condition, cleared=True)["withdrawn"]
        state.pop("open_condition", None)
    _save_state(path, state, result)
    return result
