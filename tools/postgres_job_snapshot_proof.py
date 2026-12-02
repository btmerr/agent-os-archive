#!/usr/bin/env python3
"""Qualify a closed real job snapshot in a synthetic private project, not cutover."""

import argparse
from collections.abc import Mapping
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import stat
import sys
from tempfile import TemporaryDirectory
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agentos.graph import Graph
from agentos.storage.blobs import BlobStore
from agentos.storage.database import Scope, StorageError
from agentos.storage.identity import IdentityAdmin
from agentos.storage.job_import import MissingStream, import_jobs
from agentos.storage.recovery import verify
from tools.postgres_rehearsal import native_fixture


class Inventory(Mapping):
    """Stage bytes once; keep the largest transcript, not all transcripts, in RAM."""
    def __init__(self, blobs):
        self.blobs, self.entries = blobs, {}

    def __iter__(self):
        return iter(self.entries)

    def __len__(self):
        return len(self.entries)

    def __getitem__(self, key):
        value = self.entries[key]
        return value if isinstance(value, MissingStream) else self.blobs.read(value)


def inventory(snapshot, artifact_root, blobs):
    root = artifact_root.resolve(strict=True)
    observed = datetime.now(timezone.utc).isoformat()
    result = Inventory(blobs)
    graph = Graph.open_readonly(snapshot)
    try:
        jobs = graph.operational().execute("SELECT job_id,current_attempt,stream_path FROM planning_jobs ORDER BY job_id").fetchall()
        for job in jobs:
            if not job["stream_path"]:
                continue
            if not re.fullmatch(r"[A-Za-z0-9_-]+", job["job_id"]):
                raise StorageError("rehearsal.nonstandard_job_id")
            directory = Path(job["stream_path"]).parent
            for attempt in graph.operational().execute("SELECT attempt FROM planning_job_attempts WHERE job_id=? ORDER BY attempt", (job["job_id"],)):
                number = attempt["attempt"]
                path = directory / f"{job['job_id']}-{number}.jsonl"
                if number == job["current_attempt"] and path != Path(job["stream_path"]):
                    raise StorageError("rehearsal.nonstandard_stream_path")
                resolved = path.resolve()
                if not resolved.is_relative_to(root):
                    raise StorageError("rehearsal.stream_outside_approved_root")
                try:
                    descriptor = os.open(resolved, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                except FileNotFoundError:
                    result.entries[(job["job_id"], number)] = MissingStream(f"Not present in the host inventory at {observed}; creation versus later loss is unknown.")
                    continue
                with os.fdopen(descriptor, "rb") as stream:
                    before = os.fstat(stream.fileno())
                    if not stat.S_ISREG(before.st_mode) or before.st_size > 64 * 1024 * 1024:
                        raise StorageError("rehearsal.stream_not_bounded_regular_file")
                    body = stream.read(64 * 1024 * 1024 + 1)
                    after = os.fstat(stream.fileno())
                    if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns) or len(body) != before.st_size:
                        raise StorageError("rehearsal.stream_changed_during_capture")
                    result.entries[(job["job_id"], number)] = blobs.put(body)
        return [row["job_id"] for row in jobs], result
    finally:
        graph.close()


def prove(snapshot, artifact_root, binaries):
    started = time.monotonic()
    with TemporaryDirectory(prefix="aos-real-job-proof-") as directory, native_fixture(binaries) as (_, admin):
        blobs = BlobStore(Path(directory) / "bodies")
        jobs, streams = inventory(snapshot, artifact_root, blobs)
        catalog = IdentityAdmin(admin)
        workspace = catalog.workspace("closed snapshot rehearsal")
        person = catalog.person(workspace, "synthetic fixture identity")
        principal = catalog.principal(workspace, person, provider="proof", subject="fixture")
        project = catalog.project(workspace, "synthetic partition; not a production mapping")
        catalog.membership(workspace, project, principal, "owner")
        imported = import_jobs(admin, snapshot, Scope(workspace, principal), job_projects=dict.fromkeys(jobs, project), streams=streams, blobs=blobs)
        restored = verify(admin, workspace, blobs)
        assert restored["healthy"]
        return {"schema": "agentos.closed-job-snapshot-proof.v1", "jobs": imported["jobs"],
                "attempts": imported["attempts"], "recoveries": imported["recoveries"],
                "transcripts_staged": sum(isinstance(value, dict) for value in streams.entries.values()),
                "known_unavailable_transcripts": imported["known_unavailable_streams"],
                "rows_and_available_bytes_verified": restored["healthy"], "elapsed_seconds": round(time.monotonic() - started, 3),
                "production_project_mapping_qualified": False, "live_artifacts_read_only": True,
                "production_database_changed": False, "service_integration_complete": False}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--snapshot", type=Path, required=True)
    parser.add_argument("--artifact-root", type=Path, required=True)
    parser.add_argument("--postgres-bin", type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps(prove(args.snapshot, args.artifact_root, args.postgres_bin), indent=2))
