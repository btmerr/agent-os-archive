#!/usr/bin/env python3
"""Advisory Delegation Frontier report for historical missions.

Read-only: loads the state-root graph, compares observed routes against
uncertainty-labeled counterfactuals, and surfaces owner-directive
divergences from class/engine ledger recommendations. Never mutates the
graph and never changes execution routing.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

STATE_ROOT = Path(os.environ.get(
    "AGENTOS_STATE_ROOT", Path.home() / ".local/state/agent-os-v1"))


def build_report(state_root: Path, *, limit: int | None = None) -> dict:
    from agentos.delegation_frontier import compare_delegation_routes
    from agentos.projections import canonical_mission_rows
    from agentos.report_graph import open_report_graph
    from agentos.scoreboard import compute

    path = state_root / "graph.sqlite3"
    with open_report_graph(path, explicit=False) as graph:
        rows = canonical_mission_rows(graph, tolerate_missing=True)
        if limit is not None and limit >= 0:
            rows = list(rows)[:limit]
        # Reuse scoreboard's routing ledger rows (same settlement semantics).
        ledger_rows = []
        try:
            board = compute(graph, rows)
            ledger_rows = (board.get("routing_ledger") or {}).get("rows") or []
        except Exception:  # noqa: BLE001 — ledger optional for the comparison
            ledger_rows = []
        return compare_delegation_routes(
            graph, rows, ledger_rows=ledger_rows)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--state-root", type=Path, default=STATE_ROOT,
        help="Agent OS state root (default: $AGENTOS_STATE_ROOT or ~/.local/state/agent-os-v1)")
    parser.add_argument(
        "--limit", type=int, default=None,
        help="optional cap on missions considered (canonical row order)")
    parser.add_argument(
        "--json", action="store_true",
        help="emit machine-readable JSON instead of text")
    parser.add_argument(
        "--fixture", type=Path, default=None,
        help="analyze a fixture JSON document instead of the live graph")
    args = parser.parse_args(argv)

    if args.fixture is not None:
        from agentos.delegation_frontier import (
            analyze_fixture_document, format_report_text,
        )
        document = json.loads(args.fixture.read_text(encoding="utf-8"))
        report = analyze_fixture_document(document)
    else:
        from agentos.delegation_frontier import format_report_text
        from agentos.report_graph import ReportGraphError
        try:
            report = build_report(args.state_root, limit=args.limit)
        except ReportGraphError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1

    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True, default=str))
    else:
        sys.stdout.write(format_report_text(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
