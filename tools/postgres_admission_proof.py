#!/usr/bin/env python3
"""Disposable admission-evidence proof, including exact cold restore."""

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agentos.storage.admission_assessments import AdmissionAssessmentStore, comparison
from agentos.storage.blobs import BlobStore
from agentos.storage.database import Database, Scope, StorageError
from agentos.storage.project_graph import ProjectGraph
from agentos.storage.recovery import verify
from agentos.storage.workflow import WorkflowStore
from tools.postgres_core_proof import rejected
from tools.postgres_rehearsal import native_fixture, scoped_identity, restored_native_fixture

FIELDS = {"kind": "admission.assessment", "mission_id": "assessment-mission", "requested_engine": "codex"}
READY = "2026-09-09T00:00:00Z"


def exercise(admin, database, scope, reader, project, private, blobs):
    import psycopg

    graph = ProjectGraph(database, scope, project)
    store = AdmissionAssessmentStore(graph)
    WorkflowStore(database).create(scope, project, mission_id="assessment-mission", goal="assessment proof", key="create")
    with ThreadPoolExecutor(max_workers=2) as pool:
        same = list(pool.map(lambda _: store.record("assessment-mission", READY, FIELDS), range(2)))
    assert same[0] == same[1]
    assert store.record("assessment-mission", "changed-clock", FIELDS) == same[0]
    assert len(graph.nodes_of_type("Evidence")) == 1
    changed = {**FIELDS, "host_occupancy": {"local": 1}}
    recorded = store.record("assessment-mission", "new-ready-candidate", changed)
    assert recorded["ready_since"] == READY and len(graph.nodes_of_type("Evidence")) == 2
    read_only = AdmissionAssessmentStore(ProjectGraph(database, Scope(scope.workspace, reader), project))
    before = graph.mutation_token()
    assert read_only.preview("assessment-mission", "new-clock", changed) == recorded
    preview = read_only.preview("assessment-mission", "new-clock", FIELDS)
    assert preview["ready_since"] == READY and preview != recorded
    assert graph.mutation_token() == before
    rejected(psycopg.errors.InsufficientPrivilege, lambda: read_only.record("assessment-mission", READY, changed))
    alternate = AdmissionAssessmentStore(ProjectGraph(database, scope, private))
    rejected(StorageError, lambda: alternate.preview("assessment-mission", READY, changed))
    rejected(StorageError, lambda: read_only.preview("assessment-mission", READY, {**FIELDS, "mission_id": "other"}))
    rejected(StorageError, lambda: alternate.record("assessment-mission", READY, changed))
    rejected(StorageError, lambda: store.record("assessment-mission", READY, {**FIELDS, "mission_id": "other"}))
    with patch("agentos.storage.admission_assessments.append", side_effect=RuntimeError("journal unavailable")):
        rejected(RuntimeError, lambda: store.record("assessment-mission", READY, FIELDS))
    assert store.record("assessment-mission", READY, changed) == recorded
    assert len(graph.nodes_of_type("Evidence")) == 2
    # Synthetic imported state is isolated to this disposable boundary test.
    admin.execute("INSERT INTO agentos.admission_holds(workspace_id,project_id,mission_id,kind,source_id,status,source_position) "
                  "SELECT %s,%s,'assessment-mission','assessment','fixture-assessment','reconciliation_required',position "
                  "FROM agentos.journal_heads WHERE workspace_id=%s", (scope.workspace, project, scope.workspace))
    rejected(StorageError, lambda: store.record("assessment-mission", READY, changed))
    rejected(StorageError, lambda: read_only.preview("assessment-mission", READY, changed))
    admin.execute("DELETE FROM agentos.admission_holds WHERE source_id='fixture-assessment'")
    assert verify(admin, scope.workspace, blobs)["healthy"]
    with admin.transaction():
        admin.execute("UPDATE agentos.admission_assessments SET fingerprint='drift' WHERE mission_id='assessment-mission'")
        assert not comparison(admin, scope.workspace)["equal"]
        raise psycopg.Rollback()
    with database.transaction(scope) as conn:
        rejected(psycopg.errors.InsufficientPrivilege, lambda: conn.execute("DELETE FROM admission_assessments"))
    return recorded


def prove(binaries):
    from psycopg.conninfo import make_conninfo

    with TemporaryDirectory(prefix="aos-admission-proof-") as directory, native_fixture(binaries) as (dsn, admin):
        root = Path(directory)
        blobs = BlobStore(root / "bodies")
        scope, reader, project, private = scoped_identity(admin, "admission evidence proof")
        database = Database(make_conninfo(dsn, user="aos_runtime"))
        try:
            recorded = exercise(admin, database, scope, reader, project, private, blobs)
        finally:
            database.close()
        with restored_native_fixture(binaries, admin, scope.workspace, root, blobs, []) as (restored, restored_blobs):
            database = Database(make_conninfo(restored.info.dsn, user="aos_runtime"))
            try:
                graph = ProjectGraph(database, scope, project)
                store = AdmissionAssessmentStore(graph)
                assert store.record("assessment-mission", "after-restore", {**FIELDS, "host_occupancy": {"local": 1}}) == recorded
                assert len(graph.nodes_of_type("Evidence")) == 2
                assert verify(restored, scope.workspace, restored_blobs)["healthy"]
            finally:
                database.close()
    return {"concurrent_assessments_record_one_fact": True, "ready_time_survives_changed_assessment_and_restart": True,
            "read_only_preview_keeps_ready_time_without_mutation": True,
            "scope_and_import_hold_denials": True, "journal_failure_rolls_back_evidence_and_current_state": True,
            "cold_replay_and_restore_equal": True, "production_connected": False, "capacity_granted": False}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--postgres-bin", type=Path, required=True)
    print(json.dumps(prove(parser.parse_args().postgres_bin), indent=2))
