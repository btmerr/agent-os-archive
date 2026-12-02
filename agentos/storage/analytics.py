"""Named, reproducible reports over private exports; no production connection."""

import argparse
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import subprocess
import sys

from .database import StorageError
from .exports import read_manifest, _digest, TABLES


def _parts(directory):
    root, current = directory.parent, directory
    manifests, paths, seen = [], {table: [] for table in TABLES}, set()
    while True:
        if current.name in seen or len(seen) >= 10000:
            raise StorageError("storage.export_chain_invalid")
        seen.add(current.name)
        manifest = read_manifest(current)
        if manifests:
            child = manifests[-1]
            if _digest(current / "manifest.json") != child["previous_sha256"]:
                raise StorageError("storage.export_parent_mismatch")
            for key in ("workspace", "project", "principal", "permissions", "metric_version"):
                if child[key] != manifest[key]:
                    raise StorageError("storage.export_scope_changed")
            if any(child["cursors"][table] < manifest["cursors"][table] for table in TABLES):
                raise StorageError("storage.export_cursor_reversed")
        manifests.append(manifest)
        for table in paths:
            paths[table].append(str(current / (table + ".parquet")))
        previous = manifest["previous"]
        if previous is None:
            return manifests[0], paths
        if Path(previous).name != previous or not previous.startswith("export-"):
            raise StorageError("storage.invalid_export_parent")
        current = root / previous


def report(directory, *, days=7):
    """Run only in a report worker. No arbitrary SQL or connection string input."""
    import duckdb

    if type(days) is not int or not 1 <= days <= 365:
        raise ValueError("storage.invalid_report_window")
    directory = Path(directory)
    manifest, paths = _parts(directory)
    until = datetime.fromisoformat(manifest["observed_at"])
    since = until - timedelta(days=days)
    with duckdb.connect(config={"threads": 1, "memory_limit": "256MB", "max_temp_directory_size": "0B",
                                "allow_community_extensions": False,
                                "autoload_known_extensions": False, "autoinstall_known_extensions": False}) as conn:
        for table, files in paths.items():
            conn.read_parquet(files).create_view(table)
        conn.execute("SET allowed_paths=?", [[name for files in paths.values() for name in files]])
        conn.execute("SET enable_external_access=false")
        conn.execute("SET lock_configuration=true")
        conn.execute("""CREATE TEMP TABLE recent_runs AS SELECT id FROM nodes WHERE type='Run'
            AND try_cast(created_at AS TIMESTAMPTZ) BETWEEN ? AND ?""", [since, until])
        conn.execute("""CREATE TEMP TABLE usage AS
            SELECT run_id,cost_usd,tokens,usage_id FROM (
              SELECT e.src AS run_id,u.cost_usd,u.tokens,u.id AS usage_id,
                row_number() OVER (PARTITION BY e.src ORDER BY u.source_order DESC) AS chosen
              FROM edges e JOIN nodes u ON u.id=e.dst JOIN recent_runs r ON r.id=e.src
              WHERE e.kind='asserted' AND e.type='produced' AND u.event_kind='run.usage'
                AND try_cast(u.created_at AS TIMESTAMPTZ)<=?
            ) WHERE chosen=1""", [until])
        runs, priced, observed = conn.execute("""SELECT count(*),count(u.cost_usd),coalesce(sum(u.cost_usd),0)
            FROM recent_runs r LEFT JOIN usage u ON u.run_id=r.id""").fetchone()
        conn.execute("""CREATE TEMP TABLE deliveries AS SELECT DISTINCT m.id AS mission_id,r.id AS run_id,receipt.id AS receipt_id
            FROM nodes receipt JOIN nodes r ON r.id=receipt.run_id AND r.type='Run'
            JOIN edges e ON e.dst=r.id AND e.type='executed_as' AND e.kind='asserted'
            JOIN nodes m ON m.id=e.src AND m.type='Mission'
            WHERE receipt.type='Receipt' AND receipt.effect='merge'
              AND try_cast(receipt.created_at AS TIMESTAMPTZ) BETWEEN ? AND ?
            """, [since, until])
        delivery_missions, delivery_rows = conn.execute("SELECT count(DISTINCT mission_id),count(*) FROM deliveries").fetchone()
        deliveries = conn.execute("SELECT * FROM deliveries ORDER BY mission_id,run_id,receipt_id LIMIT 50").fetchall()
        states = conn.execute("""WITH facts AS (
              SELECT mission_id,state,2 AS priority,position AS position FROM journal WHERE mission_id IS NOT NULL
              UNION ALL SELECT mission_id,state,1,source_order FROM nodes
                WHERE event_kind='workflow.transition' AND mission_id IS NOT NULL
            ), ranked AS (SELECT *,row_number() OVER (PARTITION BY mission_id ORDER BY priority DESC,position DESC) AS chosen FROM facts)
            SELECT coalesce(r.state,'UNKNOWN'),count(*) FROM nodes m
              LEFT JOIN ranked r ON r.mission_id=m.id AND r.chosen=1
              WHERE m.type='Mission' GROUP BY r.state ORDER BY r.state""").fetchall()
        missing = [row[0] for row in conn.execute("""SELECT r.id FROM recent_runs r LEFT JOIN usage u ON u.run_id=r.id
            WHERE u.cost_usd IS NULL ORDER BY r.id LIMIT 50""").fetchall()]
        return {"schema": "agentos.project-report.v1", "metric_version": manifest["metric_version"],
                "workspace": manifest["workspace"], "project": manifest["project"],
                "as_of": manifest["observed_at"], "days": days,
                "export_manifest_sha256": _digest(directory / "manifest.json"),
                "current_states": [{"state": state, "missions": count} for state, count in states],
                "missions_with_merge_receipts": delivery_missions,
                "delivery_evidence": [{"mission_id": mission, "run_id": run, "receipt_id": receipt}
                                      for mission, run, receipt in deliveries[:50]],
                "delivery_evidence_truncated": delivery_rows > 50,
                "cost": {"runs": runs, "priced_runs": priced, "coverage": priced / runs if runs else None,
                         "observed_usd": observed, "total_usd": observed if runs == priced else None,
                         "missing_run_ids": missing, "missing_ids_truncated": runs - priced > len(missing)},
                "production_queries": 0, "raw_bodies_exported": False}


def run_report(directory, *, days=7, timeout=60):
    """Separate process, bounded wall time, and no inherited source credentials."""
    completed = subprocess.run([sys.executable, "-B", "-m", "agentos.storage.analytics", str(directory), "--days", str(days)],
                               cwd=Path(__file__).resolve().parents[2],
                               env={"PATH": os.defpath, "LANG": "en_US.UTF-8", "PYTHONDONTWRITEBYTECODE": "1"},
                               capture_output=True, text=True, timeout=timeout, check=True)
    return json.loads(completed.stdout)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--days", type=int, default=7)
    arguments = parser.parse_args()
    print(json.dumps(report(arguments.directory, days=arguments.days), indent=2))
