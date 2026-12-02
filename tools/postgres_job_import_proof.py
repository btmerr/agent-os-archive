#!/usr/bin/env python3
"""Rehearse exact planning-ledger preservation without launching any provider."""

import argparse
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agentos.graph import _DDL as GRAPH_DDL, SCHEMA_VERSION
from agentos.oracle.jobs import _DDL
from agentos.storage import recovery
from agentos.storage.blobs import BlobStore
from agentos.storage.database import Database, Scope, StorageError
from agentos.storage.identity import IdentityAdmin
from agentos.storage.job_import import MissingStream, import_jobs
from agentos.storage.job_recoveries import JobRecoveries
from agentos.storage.jobs import JobStore
from tools.postgres_core_proof import rejected
from tools.postgres_rehearsal import native_fixture


def source_fixture(path):
    # A closed legacy archive: an empty graph schema plus hand-shaped planning rows.
    with closing(sqlite3.connect(path)) as source:
        source.executescript(GRAPH_DDL)
        source.execute("INSERT INTO meta VALUES('schema_version',?)", (str(SCHEMA_VERSION),))
        source.executescript(_DDL)
        source.execute("INSERT INTO planning_jobs VALUES('legacy','plan','{ \"idea_id\": \"idea\" }','{ \"engine\": \"fixture\" }',"
                       "1700000000,'/not-followed/private.jsonl',NULL,'idea','idea',NULL,'old','new',2)")
        source.execute("INSERT INTO planning_job_attempts VALUES('legacy',1,'error',1700000001,1700000002,'provider_failed','exact detail','manual','why','high')")
        source.execute("INSERT INTO planning_job_attempts VALUES('legacy',2,'running',1700000003,NULL,NULL,NULL,'auto','again','xhigh')")
        source.execute("INSERT INTO planning_job_retries VALUES(17,'legacy',1,'base_freshness','{ \"old_base\": 42 }',1700000001.5)")
        source.execute("INSERT INTO planning_jobs SELECT 'no-stream',kind,request_json,meta_json,accepted_at,"
                       "'/not-followed/missing.jsonl',NULL,association_type,association_id,NULL,NULL,NULL,1 FROM planning_jobs")
        source.execute("INSERT INTO planning_job_attempts(job_id,attempt,status,error_code) VALUES('no-stream',1,'error','roles.unknown')")
        source.commit()


def prove(binaries):
    from psycopg.conninfo import make_conninfo

    with TemporaryDirectory(prefix="aos-job-import-") as root, native_fixture(binaries) as (dsn, admin):
        catalog = IdentityAdmin(admin)
        workspace = catalog.workspace("planning import")
        person = catalog.person(workspace, "fixture")
        principal = catalog.principal(workspace, person, provider="proof", subject="fixture")
        project = catalog.project(workspace, "fixture")
        catalog.membership(workspace, project, principal, "owner")
        scope = Scope(workspace, principal)
        blobs = BlobStore(Path(root) / "blobs")
        snapshot = Path(root) / "closed.sqlite3"
        source_fixture(snapshot)
        streams = {("legacy", 1): b"first exact transcript\n", ("legacy", 2): b"partial second transcript\n",
                   ("no-stream", 1): MissingStream("Observed absent in this closed fixture; no transcript was created.")}
        def adopt(mapping=None, bodies=None):
            return import_jobs(admin, snapshot, scope, job_projects={"legacy": project, "no-stream": project} if mapping is None else mapping,
                               streams=streams if bodies is None else bodies, blobs=blobs)
        rejected(StorageError, lambda: adopt(mapping={}))
        rejected(StorageError, lambda: adopt(bodies={}))
        with patch("agentos.storage.job_import.comparison", return_value={"equal": False}):
            rejected(StorageError, adopt)
        assert admin.execute("SELECT count(*) FROM agentos.jobs").fetchone()[0] == 0
        report = adopt()
        assert (report["jobs"], report["attempts"], report["recoveries"]) == (2, 3, 1)
        assert report["known_unavailable_streams"] == 1
        archive = blobs.read_json(report["source_archives"][0])
        assert archive["job"]["request_json"] == '{ "idea_id": "idea" }'
        assert archive["attempts"][1]["status"] == "running"
        assert archive["retries"][0]["retry_id"] == 17
        rejected(StorageError, adopt)
        runtime = Database(make_conninfo(dsn, user="aos_runtime"))
        try:
            jobs = JobStore(runtime, blobs)
            imported = jobs.get(scope, project, "legacy")
            assert imported["status"] == "error" and imported["attempts"][1]["error_code"] == "worker_outcome_unknown"
            assert imported["accepted_at"].timestamp() == 1700000000
            assert blobs.read_json(imported["attempts"][0]["error_ref"]) == "exact detail"
            assert blobs.read(imported["attempts"][1]["stream_ref"]) == streams[("legacy", 2)]
            coverage = recovery.verify(admin, workspace, blobs)
            assert coverage["healthy"] and coverage["known_unavailable_legacy_streams"] == 1
            assert not coverage["all_recorded_legacy_streams_available"]
            rejected(StorageError, lambda: jobs.retry(scope, project, "legacy", expected_version=imported["version"], reason="unsafe"))
            jobs.retry(scope, project, "legacy", expected_version=imported["version"], reason="fixture only",
                       reconciliation={"safe_to_retry": True, "evidence": "No provider exists in this fixture."})
            worker = jobs.claim(scope, project, "legacy", expected_version=imported["version"] + 1)
            assert not JobRecoveries(runtime, blobs).reserve(scope, project, "legacy", worker["token"],
                retry_class="base_freshness", trigger={}, key="new", limit=1)
            assert recovery.verify(admin, workspace, blobs)["healthy"]
            # Even after subsequent native work, the source archive is required.
            archive_path = blobs.path(report["source_archives"][0]["sha256"])
            retained = archive_path.with_suffix(".retained")
            archive_path.rename(retained)
            try:
                rejected(StorageError, lambda: recovery.verify(admin, workspace, blobs))
            finally:
                retained.rename(archive_path)
        finally:
            runtime.close()
        return {"schema": "agentos.planning-import-proof.v1", "source_rows_and_streams_retained": True,
                "missing_mapping_or_stream_refused": True, "failed_comparison_rolled_back": True,
                "running_job_not_reexecuted": True, "legacy_budget_still_consumed": True,
                "known_missingness_retained_without_fabricated_bytes": True,
                "subsequent_native_history_verified": True, "production_connected": False,
                "historical_host_inventory_verified": False, "service_integration_complete": False}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--postgres-bin", type=Path, required=True)
    print(json.dumps(prove(parser.parse_args().postgres_bin), indent=2))
