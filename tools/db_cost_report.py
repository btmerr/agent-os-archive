#!/usr/bin/env python3
"""Report what the database spends its time on, from pg_stat_statements.

Read-only. Connects with the private administration DSN file (default
<state root>/postgres/admin.dsn) inside a READ ONLY transaction; the DSN is
never printed. Every figure is also shown as a per-hour rate, because the
statistics window (stats_reset to now) differs between snapshots.

  python3 tools/db_cost_report.py                       # live top statements
  python3 tools/db_cost_report.py --save snap.json      # also save a snapshot
  python3 tools/db_cost_report.py --from snap.json      # report a saved snapshot
  python3 tools/db_cost_report.py --diff before.json after.json

The snapshot format is the 2026-10-08 baseline format: captured_at,
stats_reset, top[queryid, calls, total_ms, rows, query], plus totals.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentos.storage.db_cost import TOP_LIMIT, compare, rates, read_snapshot, totals_of  # noqa: E402

QUERY_WIDTH = 90
RANKINGS = (("total time", "total_ms"), ("calls", "calls"), ("rows", "rows"))


def default_dsn_file() -> Path:
    from agentos.paths import state_root
    return state_root() / "postgres" / "admin.dsn"


def live_snapshot(dsn_file: Path, limit: int) -> dict | None:
    """Read pg_stat_statements once, read-only. Errors name only their class."""
    from agentos.storage.runtime import private_text
    dsn = private_text(dsn_file).strip()
    import psycopg
    from psycopg.rows import dict_row
    with psycopg.connect(dsn, row_factory=dict_row, connect_timeout=5) as conn:
        conn.read_only = True
        with conn.transaction():
            return read_snapshot(conn, limit=limit)


def _short(query: str, width: int = QUERY_WIDTH) -> str:
    text = " ".join(str(query or "").split())
    return text if len(text) <= width else text[:width - 3] + "..."


def _number(value: float) -> str:
    for size, suffix in ((1e9, "G"), (1e6, "M"), (1e3, "k")):
        if abs(value) >= size:
            return f"{value / size:.1f}{suffix}"
    return f"{value:.0f}"


def report(snapshot: dict, limit: int = 15) -> str:
    """Top statements by total time, calls and rows, with share and per-hour rate."""
    totals = totals_of(snapshot)
    try:
        measured = rates(snapshot)
        hours = measured["window"]["hours"]
    except ValueError:
        measured, hours = None, None
    lines = [f"pg_stat_statements captured {snapshot.get('captured_at')}, since {snapshot.get('stats_reset')}"
             + (f" ({hours:.1f} h)" if hours else " (window unknown)")]
    per_hour = (lambda value: f"{_number(value / hours)}/h") if hours else (lambda value: "-")
    lines.append(f"Totals: {_number(totals['calls'])} calls ({per_hour(totals['calls'])}), "
                 f"{totals['total_ms'] / 1000:,.0f} s execution ({per_hour(totals['total_ms'] / 1000).replace('/h', ' s/h')}), "
                 f"{_number(totals['rows'])} rows ({per_hour(totals['rows'])})"
                 + ("" if isinstance(snapshot.get("totals"), dict) else " [sum of saved top rows]"))
    for title, key in RANKINGS:
        rows = sorted(snapshot.get("top") or (), key=lambda row: row.get(key) or 0, reverse=True)[:limit]
        lines.append("")
        lines.append(f"Top {len(rows)} by {title}:")
        lines.append(f"  {'share':>6} {'total_s':>9} {'calls':>8} {'rows':>8} {'per hour':>10}  query")
        for row in rows:
            share = (row.get(key) or 0) / totals[key] * 100 if totals[key] else 0.0
            value = (row.get(key) or 0) / 1000 if key == "total_ms" else (row.get(key) or 0)
            rate = per_hour(value) if key != "total_ms" or not hours else f"{value / hours:,.0f} s/h"
            lines.append(f"  {share:5.1f}% {row.get('total_ms', 0) / 1000:9,.0f} {_number(row.get('calls', 0)):>8} "
                         f"{_number(row.get('rows', 0)):>8} {rate:>10}  {_short(row.get('query'))}")
    return "\n".join(lines)


def _change(before: float, after: float) -> str:
    if before == 0:
        return "new" if after else "-"
    return f"{(after - before) / before * 100:+.0f}%"


def diff_report(before: dict, after: dict, limit: int = 20) -> str:
    """Before/after per-hour rates for the totals and the top statements."""
    first, second = compare(before, after)
    lines = [f"Before: {first['window']['start']} to {first['window']['end']} ({first['window']['hours']:.1f} h)",
             f"After:  {second['window']['start']} to {second['window']['end']} ({second['window']['hours']:.1f} h, "
             f"{'interval between the snapshots' if second['window']['basis'] == 'interval' else 'own window'})",
             ""]
    for label, key, scale in (("calls per hour", "calls_per_hour", 1), ("execution s per hour", "exec_seconds_per_hour", 1),
                              ("rows per hour", "rows_per_hour", 1)):
        a, b = first["totals"][key] * scale, second["totals"][key] * scale
        lines.append(f"  {label:<22} {_number(a):>9} -> {_number(b):>9}  {_change(a, b)}")
    earlier = {row["queryid"]: row for row in first["statements"]}
    later = {row["queryid"]: row for row in second["statements"]}
    ranked = sorted(set(earlier) | set(later), key=lambda queryid: max(
        earlier.get(queryid, {}).get("exec_seconds_per_hour", 0), later.get(queryid, {}).get("exec_seconds_per_hour", 0)),
        reverse=True)[:limit]
    lines.append("")
    lines.append(f"Top {len(ranked)} statements by execution seconds per hour (before -> after):")
    lines.append(f"  {'exec s/h':>19} {'change':>7} {'calls/h':>19}  query")
    for queryid in ranked:
        a, b = earlier.get(queryid, {}), later.get(queryid, {})
        note = " [entered top]" if b.get("entered_top") else " [re-added]" if b.get("readded") else ""
        note += " [not in after top]" if queryid in earlier and queryid not in later else ""
        lines.append(f"  {a.get('exec_seconds_per_hour', 0):8,.1f} -> {b.get('exec_seconds_per_hour', 0):8,.1f} "
                     f"{_change(a.get('exec_seconds_per_hour', 0), b.get('exec_seconds_per_hour', 0)):>7} "
                     f"{_number(a.get('calls_per_hour', 0)):>8} -> {_number(b.get('calls_per_hour', 0)):>8}  "
                     f"{_short((b or a).get('query'), 70)}{note}")
    return "\n".join(lines)


def _load(path: Path) -> dict:
    value = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(value, dict) or not isinstance(value.get("top"), list) or "captured_at" not in value:
        raise ValueError(f"{path} is not a pg_stat_statements snapshot")
    return value


def main(argv=None, *, snapshot_reader=live_snapshot) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--dsn-file", type=Path, default=None,
                        help="private administration DSN file (default <state root>/postgres/admin.dsn)")
    parser.add_argument("--limit", type=int, default=15, help="rows per ranking (default 15)")
    parser.add_argument("--save", type=Path, help="also write the live snapshot to this file")
    parser.add_argument("--from", dest="source", type=Path, help="report a saved snapshot instead of the live database")
    parser.add_argument("--diff", nargs=2, type=Path, metavar=("BEFORE", "AFTER"),
                        help="compare two saved snapshots as per-hour rates")
    args = parser.parse_args(argv)
    if args.limit < 1:
        parser.error("--limit must be at least 1")
    try:
        if args.diff:
            print(diff_report(_load(args.diff[0]), _load(args.diff[1]), limit=args.limit))
            return 0
        if args.source:
            print(report(_load(args.source), limit=args.limit))
            return 0
        snapshot = snapshot_reader(args.dsn_file or default_dsn_file(), max(args.limit, TOP_LIMIT))
    except (OSError, ValueError, KeyError) as exc:
        print(f"db_cost_report: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:  # a connection or SQL error: never echo connection details
        if type(exc).__name__ == "StorageError":  # stable storage.* codes carry no secret
            print(f"db_cost_report: {exc}", file=sys.stderr)
            return 2
        print(f"db_cost_report: database read failed ({type(exc).__name__}"
              f"{', sqlstate ' + exc.sqlstate if getattr(exc, 'sqlstate', None) else ''})", file=sys.stderr)
        return 1
    if snapshot is None:
        print("db_cost_report: pg_stat_statements is not installed in this database", file=sys.stderr)
        return 1
    if args.save:
        args.save.write_text(json.dumps(snapshot, indent=1) + "\n", encoding="utf-8")
    print(report(snapshot, limit=args.limit))
    if args.save:
        print(f"\nSaved snapshot: {args.save}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
