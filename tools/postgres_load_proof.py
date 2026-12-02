#!/usr/bin/env python3
"""Bounded local PostgreSQL load probe. No production connection or model calls.

This is not the separate-host 30-minute qualification in the migration plan.
It seeds real immutable graph rows with skewed projects, payloads, and degree.
"""

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import shutil
import sys
import tempfile
import threading
import time
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agentos.graph import _chain_hash, _envelope_commitment, _envelope_chain_hash, _edge_commitment, _edge_chain_hash
from agentos.ids import canonical_json, content_digest
from agentos.storage.database import Database, Scope
from agentos.storage.graph import GraphStore, verify
from agentos.storage.identity import IdentityAdmin
from agentos.storage.journal import append
from agentos.storage.schema import VERSION, install
from agentos.storage.workflow import WorkflowStore
from tools.postgres_rehearsal import disposable_postgres
from tools.infra_watchdog import cleanup_stale_temp, held_paths, stale_temp_roots
from agentos.paths import state_root


def seed(conn, scope, projects, count):
    from psycopg.rows import dict_row

    started, node_hash, envelope_hash = time.monotonic(), "", ""
    created = datetime.now(timezone.utc).isoformat()
    provenance = {"creator": "disposable-load-fixture"}
    provenance_bytes = canonical_json(provenance).encode()
    with conn.transaction():
        conn.execute("SET LOCAL search_path TO agentos,pg_catalog")
        with conn.cursor().copy("COPY agentos.graph_nodes(workspace_id,project_id,id,source_order,type,schema_version,"
                                "payload,provenance,digest,chain_hash,envelope_commitment,envelope_chain_hash,created_at) "
                                "FROM STDIN") as copy:
            for number in range(count):
                if number % 100000 == 0:
                    if shutil.disk_usage(tempfile.gettempdir()).free < 16 * 1024**3:
                        raise RuntimeError("fixture.disk_headroom_exhausted")
                    print(json.dumps({"seeding_nodes": number, "target": count,
                                      "elapsed_seconds": round(time.monotonic() - started, 2)}), flush=True)
                project = projects[0] if number % 10 < 8 else projects[1 + (number // 10) % (len(projects) - 1)]
                size = 65536 if number % 10000 == 0 else 4096 if number % 100 == 0 else 0
                payload = {"kind": "fixture", "padding": "x" * size, "number": number}
                identity = f"fixture-{number:010}"
                digest = content_digest(payload)
                node_hash = _chain_hash(node_hash, digest)
                commitment = _envelope_commitment(identity, "Event", 1, digest, provenance, created)
                envelope_hash = _envelope_chain_hash(envelope_hash, commitment)
                copy.write_row((scope.workspace, project, identity, number + 1, "Event", 1,
                                canonical_json(payload).encode(), provenance_bytes, digest,
                                node_hash, commitment, envelope_hash, created))
        edge_hash, edge_id = "", 0
        with conn.cursor().copy("COPY agentos.graph_edges(workspace_id,project_id,id,src,dst,type,kind,weight,method,created_at,commitment,chain_hash) FROM STDIN") as copy:
            for number in range(10, min(count, 10010), 10):
                edge_id += 1
                src, dst = "fixture-0000000000", f"fixture-{number:010}"
                commitment = _edge_commitment(src, dst, "produced", "asserted", None, None, created)
                edge_hash = _edge_chain_hash(edge_hash, commitment)
                copy.write_row((scope.workspace, projects[0], edge_id, src, dst, "produced", "asserted",
                                None, None, created, commitment, edge_hash))
        conn.execute("UPDATE agentos.graph_heads SET node_position=%s,node_hash=%s,envelope_hash=%s,edge_position=%s,edge_hash=%s "
                     "WHERE workspace_id=%s", (count, node_hash, envelope_hash, edge_id, edge_hash, scope.workspace))
        conn.execute("SELECT set_config('agentos.workspace_id',%s,true),set_config('agentos.principal_id',%s,true)",
                     (str(scope.workspace), str(scope.principal)))
        with conn.cursor(row_factory=dict_row) as cursor:
            append(cursor, scope, projects[0], stream="fixture:seed", version=0, kind="fixture.seeded",
                   payload={"nodes": count, "edges": edge_id, "projects": len(projects)})
    conn.execute("ANALYZE agentos.graph_nodes")
    conn.execute("ANALYZE agentos.graph_edges")
    print(json.dumps({"seeded_nodes": count, "seed_seconds": round(time.monotonic() - started, 2)}), flush=True)


def workload(database, scope, projects, seconds):
    workflow = WorkflowStore(database)
    results = []
    started = time.monotonic()

    def one(number, scheduled):
        writing = number % 5 == 0
        project = projects[0] if number % 10 < 8 else projects[1 + number % (len(projects) - 1)]
        try:
            if writing:
                workflow.create(scope, project, mission_id=f"load-{number}", goal="disposable transaction", key=f"load-{number}")
            else:
                with database.transaction(scope) as conn:
                    graph = GraphStore(conn, scope, project)
                    if project == projects[0] and number % 2:
                        graph.neighbors("fixture-0000000000", limit=20)
                    else:
                        graph.nodes_of_type("Event", limit=20)
            return writing, (time.monotonic() - scheduled) * 1000, None
        except Exception as exc:
            return writing, (time.monotonic() - scheduled) * 1000, type(exc).__name__

    with ThreadPoolExecutor(max_workers=100) as workers:
        pending = []
        for number in range(seconds * 125):
            scheduled = started + number / 125
            time.sleep(max(0, scheduled - time.monotonic()))
            pending.append(workers.submit(one, number, scheduled))
            if number and number % 1250 == 0:
                print(json.dumps({"scheduled_requests": number, "workload_seconds": round(time.monotonic() - started, 2)}), flush=True)
        results = [future.result() for future in pending]
    elapsed = time.monotonic() - started
    barrier = threading.Barrier(100)

    def burst(number):
        barrier.wait(timeout=10)
        return one(1000000 + number, time.monotonic())

    with ThreadPoolExecutor(max_workers=100) as workers:
        burst_results = list(workers.map(burst, range(100)))

    def summary(writing):
        samples = sorted(ms for write, ms, error in results if write == writing and error is None)
        errors = [error for write, _, error in results if write == writing and error is not None]
        return {"completed": len(samples), "errors": errors[:20], "error_count": len(errors),
                "throughput_per_second": round(len(samples) / elapsed, 3),
                "p95_ms": round(samples[math.ceil(len(samples) * .95) - 1], 3) if samples else None,
                "p99_ms": round(samples[math.ceil(len(samples) * .99) - 1], 3) if samples else None}

    return {"elapsed_seconds": round(elapsed, 3), "max_client_workers": 100, "pool_max": 20,
            "simultaneous_call_burst": {"calls": 100, "errors": sum(error is not None for _, _, error in burst_results),
                                       "max_ms": round(max(ms for _, ms, _ in burst_results), 3)},
            "reads": summary(False), "commands": summary(True)}


def prove(binaries, *, nodes=10000, seconds=10):
    import psycopg
    from psycopg.conninfo import make_conninfo

    if not 10000 <= nodes <= 1000000 or not 1 <= seconds <= 60:
        raise ValueError("fixture.local_probe_out_of_bounds")
    root = state_root()
    cleanup_stale_temp(analytics_roots=[str(root / "analytics")], temp_roots=stale_temp_roots(),
                       now=time.time(), inspector=lambda: held_paths("/proc"),
                       actions_log=str(root / "infra-watchdog-actions.log"))
    if shutil.disk_usage(tempfile.gettempdir()).free < 20 * 1024**3:
        raise RuntimeError("fixture.insufficient_local_disk_headroom")
    with disposable_postgres(binaries) as dsn, psycopg.connect(dsn, autocommit=True) as admin:
        admin.execute("CREATE ROLE aos_runtime LOGIN NOSUPERUSER NOBYPASSRLS")
        install(admin, runtime_role="aos_runtime")
        catalog = IdentityAdmin(admin)
        workspace = catalog.workspace("load-proof")
        principal = catalog.principal(workspace, catalog.person(workspace, "fixture"), provider="proof", subject="fixture")
        projects = [uuid4() for _ in range(1000)]
        with admin.transaction():
            with admin.cursor().copy("COPY agentos.projects FROM STDIN") as copy:
                for project in projects:
                    copy.write_row((workspace, project, "fixture", None, None))
            with admin.cursor().copy("COPY agentos.memberships FROM STDIN") as copy:
                for project in projects:
                    copy.write_row((workspace, project, principal, "owner"))
        scope = Scope(workspace, principal)
        seed(admin, scope, projects, nodes)
        database = Database(make_conninfo(dsn, user="aos_runtime"), max_connections=20)
        try:
            measured = workload(database, scope, projects, seconds)
        finally:
            database.close()
        print(json.dumps({"checking_integrity_after_load": True}), flush=True)
        with admin.transaction():
            admin.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            integrity = verify(admin, workspace)["healthy"]
        size = admin.execute("SELECT pg_database_size(current_database())").fetchone()[0]
        return {"schema": "agentos.postgres-local-load.v1", "postgres_version": admin.info.server_version,
                "storage_schema_version": VERSION,
                "seed_nodes": nodes, "projects": len(projects), "database_bytes": size,
                "integrity_after_load": integrity, "workload": measured,
                "production_connected": False, "separate_host_30_minute_qualification": False}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--postgres-bin", type=Path, required=True)
    parser.add_argument("--nodes", type=int, default=10000)
    parser.add_argument("--seconds", type=int, default=10)
    args = parser.parse_args()
    print(json.dumps(prove(args.postgres_bin, nodes=args.nodes, seconds=args.seconds), indent=2), flush=True)
