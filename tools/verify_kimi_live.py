#!/usr/bin/env python3
"""Read-only, post-deploy acceptance inspection for one real Kimi mission.

This is deliberately an operator tool, not sandboxed or deterministic proof.
It never launches Kimi and never approves, mutates, delivers, or merges.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sqlite3
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentos.paths import state_root
from agentos.runner.process import RunPaths


def inspect(mission_id: str, *, db_path: Path | None = None) -> dict:
    from agentos.report_graph import open_report_graph, report_source, ReportGraphError
    from agentos.storage.database import StorageError
    database = (db_path if db_path is not None else report_source(state_root())).resolve()
    try:
        with open_report_graph(database, explicit=db_path is not None) as graph:
            return _inspect_snapshot(mission_id, graph.db_path)
    except (ReportGraphError, StorageError) as exc:
        return {"ok": False, "mission_id": mission_id, "failures": [str(exc)]}


def _inspect_snapshot(mission_id: str, database: Path) -> dict:
    failures: list[str] = []
    if not database.is_file():
        return {"ok": False, "mission_id": mission_id,
                "failures": ["deployed graph database does not exist"]}
    connection = sqlite3.connect(f"file:{database.as_posix()}?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row

    def node(node_id: str) -> dict | None:
        row = connection.execute(
            "SELECT id, type, payload FROM nodes WHERE id = ?", (node_id,)
        ).fetchone()
        return ({"id": row["id"], "type": row["type"],
                 "payload": json.loads(row["payload"])} if row else None)

    def outgoing(source: str, edge_type: str) -> list[dict]:
        rows = connection.execute(
            "SELECT n.id, n.type, n.payload FROM edges e "
            "JOIN nodes n ON n.id = e.dst "
            "WHERE e.src = ? AND e.type = ? AND e.kind = 'asserted' "
            "ORDER BY n.id", (source, edge_type)
        ).fetchall()
        return [{"id": row["id"], "type": row["type"],
                 "payload": json.loads(row["payload"])} for row in rows]

    try:
        mission = node(mission_id)
        if mission is None:
            return {"ok": False, "mission_id": mission_id,
                    "failures": ["named mission does not exist"]}
        if mission["type"] != "Mission":
            failures.append("named artifact is not a Mission")
        runs = [item for item in outgoing(mission_id, "executed_as")
                if item["type"] == "Run" and item["payload"].get("engine") == "kimi"]
        if not runs:
            failures.append("mission has no Kimi Run")
            return {"ok": False, "mission_id": mission_id, "failures": failures}
        run = runs[-1]
        paths = RunPaths(Path(str(run["payload"].get("run_dir") or "")))
        outcome = None
        try:
            outcome = json.loads(paths.outcome.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            failures.append("Kimi Run lacks a readable real provider outcome")
        if outcome is not None and (
                outcome.get("status") != "succeeded" or
                outcome.get("provider_exit_code") != 0):
            failures.append("Kimi Run provider exit is not authoritative success")
        produced = outgoing(run["id"], "produced")
        evidence = [n for n in produced if n["type"] == "Evidence" and n["payload"].get("passed")]
        if not evidence:
            failures.append("Kimi Run lacks green verification Evidence")
        usage = [n for n in produced if n["type"] == "Event" and
                 n["payload"].get("kind") == "run.usage"]
        if not usage or usage[-1]["payload"].get("tokens") is None:
            failures.append("Kimi Run lacks recorded usage")
        if not usage or not usage[-1]["payload"].get("session_id"):
            failures.append("Kimi Run lacks recorded session ID")
        reviews = [item for item in outgoing(run["id"], "reviewed_by")
                   if item["type"] == "Review" and not item["payload"].get("checkpoint")]
        if not any(n["payload"].get("approve") and
                   n["payload"].get("reviewer_engine") not in (None, "kimi")
                   for n in reviews):
            failures.append("Kimi Run lacks an approving non-Kimi Review")
        return {
            "ok": not failures, "mission_id": mission_id, "run_id": run["id"],
            "provider_exit": outcome.get("provider_exit_code") if outcome else None,
            "session_id": usage[-1]["payload"].get("session_id") if usage else None,
            "tokens": usage[-1]["payload"].get("tokens") if usage else None,
            "failures": failures, "sandboxed_proof": False,
            "production_state_mutated": False,
        }
    finally:
        connection.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mission_id", help="deployed bounded mission to inspect")
    args = parser.parse_args(argv)
    report = inspect(args.mission_id)
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
