#!/usr/bin/env python3
"""Advisory mission-difficulty and plan-lift report (read-only).

Loads the live state-root graph through
agentos.report_graph.open_report_graph, which snapshots it with the
SQLite backup API and opens the snapshot with Graph.open_readonly (or,
for --graph, opens the supplied copy read-only directly), so the live
database is never opened writable. Prints
agentos.plan_lift.estimate_plan_lift's per-mission-class decomposition
as JSON on stdout. Makes no writes.

Usage:
    python3 tools/plan_lift_report.py                  # all mission classes
    python3 tools/plan_lift_report.py --class bounded-fix
    python3 tools/plan_lift_report.py --graph PATH     # existing graph copy
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

DEFAULT_STATE_ROOT = Path.home() / ".local/state/agent-os-v1"


def run(graph, mission_class: str | None) -> dict:
    from agentos.plan_lift import estimate_plan_lift

    report = estimate_plan_lift(graph)
    if mission_class is not None:
        report["classes"] = {mission_class: report["classes"][mission_class]}
        report["class_order"] = [mission_class]
    return report


def main(argv: list[str] | None = None) -> int:
    from agentos.routing_ledger import MISSION_CLASSES

    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--graph", type=Path,
                        help="existing graph.sqlite3 copy to read")
    parser.add_argument("--state-root", type=Path, default=DEFAULT_STATE_ROOT,
                        help="live state root to snapshot (read-only)")
    parser.add_argument("--class", dest="mission_class",
                        choices=list(MISSION_CLASSES), default=None,
                        help="restrict the report to one mission class")
    args = parser.parse_args(argv)

    from agentos.report_graph import ReportGraphError, open_report_graph

    if args.graph:
        source, explicit = args.graph, True
    else:
        source, explicit = args.state_root / "graph.sqlite3", False
    try:
        with open_report_graph(source, explicit=explicit) as graph:
            report = run(graph, args.mission_class)
    except ReportGraphError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    json.dump(report, sys.stdout, indent=2, sort_keys=True)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
