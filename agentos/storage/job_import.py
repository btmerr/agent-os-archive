"""Adopt closed planning ledgers, preserving source rows and consumed budgets."""

from datetime import datetime, timezone
from dataclasses import dataclass
import json
from uuid import uuid5

from agentos.idempotency import canonical_request_digest
from agentos.postgres_import import _private_snapshot
from .database import StorageError, require_project
from .job_history import comparison, plain, record


ATTEMPT_COLUMNS = {"job_id", "attempt", "status", "started_at", "finished_at", "error_code",
                   "error_detail", "retry_kind", "retry_reason", "reasoning_effort"}
RETRY_COLUMNS = {"retry_id", "job_id", "attempt", "retry_class", "trigger", "retried_at"}


@dataclass(frozen=True)
class MissingStream:
    """An explicit inventory observation, never an empty transcript."""
    evidence: str

    def __post_init__(self):
        if not isinstance(self.evidence, str) or not self.evidence.strip() or len(self.evidence) > 2000:
            raise ValueError("storage.stream_inventory_evidence_required")


def _time(value):
    return datetime.fromtimestamp(value, timezone.utc) if value is not None else None


def _object(raw):
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise StorageError("storage.legacy_job_object_required")
    return value


def import_jobs(conn, snapshot, scope, *, job_projects, streams, blobs):
    """Administration only. Stream bytes are explicit inputs, never followed paths.

    All source rows are preserved in private, content-addressed archives.
    Current stream pointers require bytes or explicit missingness. Callers inventory older
    host artifacts separately; absence of a historic pointer does not prove
    absence of a historic transcript. Running attempts become uncertain errors.
    """
    from psycopg.rows import dict_row
    from agentos.oracle.jobs import _FINAL_JOB_COLUMNS

    with _private_snapshot(snapshot) as graph, conn.transaction():
        source = graph.operational()
        for table, columns in (("planning_jobs", set(_FINAL_JOB_COLUMNS)),
                               ("planning_job_attempts", ATTEMPT_COLUMNS), ("planning_job_retries", RETRY_COLUMNS)):
            if {row["name"] for row in source.execute(f"PRAGMA table_info({table})")} != columns:
                raise StorageError("storage.legacy_job_schema_mismatch")
        jobs = {row[0] for row in source.execute("SELECT job_id FROM planning_jobs")}
        attempts = {(row[0], row[1]) for row in source.execute("SELECT job_id,attempt FROM planning_job_attempts")}
        if jobs != set(job_projects) or any(job not in jobs for job, _ in attempts) or set(streams) - attempts:
            raise StorageError("storage.legacy_job_mapping_mismatch")
        if any(not isinstance(body, (bytes, MissingStream)) for body in streams.values()):
            raise ValueError("storage.legacy_stream_inventory_required")
        if source.execute("SELECT 1 FROM planning_job_retries r LEFT JOIN planning_job_attempts a "
                          "ON a.job_id=r.job_id AND a.attempt=r.attempt WHERE a.job_id IS NULL LIMIT 1").fetchone():
            raise StorageError("storage.legacy_retry_attempt_missing")
        conn.execute("SET LOCAL search_path TO agentos,pg_catalog")
        conn.execute("SELECT set_config('agentos.workspace_id',%s,true),set_config('agentos.principal_id',%s,true)",
                     (str(scope.workspace), str(scope.principal)))
        with conn.cursor(row_factory=dict_row) as runtime:
            runtime.execute("SELECT agentos.require_access(NULL,false)")
            for project in set(job_projects.values()):
                require_project(runtime, scope, project, write=True)
            # Take the same head lock even for an empty import.
            if runtime.execute("SELECT position FROM journal_heads WHERE workspace_id=%s FOR UPDATE", (scope.workspace,)).fetchone() is None:
                raise StorageError("storage.workspace_unavailable")
            if runtime.execute("SELECT 1 FROM jobs WHERE workspace_id=%s LIMIT 1", (scope.workspace,)).fetchone():
                raise StorageError("storage.legacy_jobs_target_not_empty")
            if runtime.execute("SELECT 1 FROM journal WHERE workspace_id=%s AND kind LIKE 'job.%%' LIMIT 1", (scope.workspace,)).fetchone():
                raise StorageError("storage.legacy_jobs_target_not_empty")
            imported = []
            for row in source.execute("SELECT * FROM planning_jobs ORDER BY job_id"):
                job = dict(row)
                history = [dict(item) for item in source.execute("SELECT * FROM planning_job_attempts WHERE job_id=? ORDER BY attempt", (job["job_id"],))]
                retries = [dict(item) for item in source.execute("SELECT * FROM planning_job_retries WHERE job_id=? ORDER BY retry_id", (job["job_id"],))]
                imported.append(_job(runtime, scope, job_projects[job["job_id"]], job, history, retries, streams, blobs))
        report = comparison(conn, scope.workspace)
        if not report["equal"]:
            raise StorageError("storage.legacy_jobs_comparison_failed")
        return {"jobs": len(imported), "attempts": report["attempts"], "recoveries": report["recoveries"],
                "source_archives": imported, "current_stream_pointers_accounted_for": True,
                "known_unavailable_streams": sum(isinstance(value, MissingStream) for value in streams.values()),
                "historical_host_inventory_verified": False, "service_ready": False}


def _job(conn, scope, project, job, attempts, retries, streams, blobs):
    from psycopg.types.json import Jsonb

    identity, selected = job["job_id"], job["current_attempt"]
    if ([row["attempt"] for row in attempts] != list(range(1, selected + 1))
            or any(row["status"] not in {"queued", "running", "done", "error"} for row in attempts)
            or any(row["status"] not in {"done", "error"} for row in attempts[:-1])):
        raise StorageError("storage.legacy_attempt_history_invalid")
    if job["stream_path"] and (identity, selected) not in streams:
        raise StorageError("storage.legacy_current_stream_missing")
    inventory = {}
    for row in attempts:
        key = (identity, row["attempt"])
        if key in streams:
            body = streams[key]
            inventory[str(row["attempt"])] = {"unavailable": body.evidence} if isinstance(body, MissingStream) else blobs.put(body)
    references = {key: value for key, value in inventory.items() if "unavailable" not in value}
    archive = blobs.put_json({"schema": "agentos.legacy-planning-job.v1", "job": job,
                              "attempts": attempts, "retries": retries, "streams": inventory})
    request = blobs.put_json(_object(job["request_json"]))
    result = blobs.put_json(json.loads(job["result_json"])) if job["result_json"] is not None else None
    head = conn.execute("SELECT position FROM journal_heads WHERE workspace_id=%s", (scope.workspace,)).fetchone()["position"]
    conn.execute("INSERT INTO jobs(workspace_id,id,project_id,kind,request_ref,meta,version,current_attempt,source_position,accepted_at,"
                 "association_type,association_id,dismissed_at,refresh_from_commit,refresh_to_commit) "
                 "VALUES(%s,%s,%s,%s,%s,%s,0,1,%s,%s,%s,%s,%s,%s,%s)",
                 (scope.workspace, identity, project, job["kind"], Jsonb(request), Jsonb(_object(job["meta_json"])), head,
                  _time(job["accepted_at"]), job["association_type"], job["association_id"], _time(job["dismissed_at"]),
                  job["refresh_from_commit"], job["refresh_to_commit"]))
    for attempt in attempts:
        number = attempt["attempt"]
        uncertain = attempt["status"] == "running"
        error = blobs.put_json(attempt["error_detail"]) if attempt["error_detail"] is not None else None
        final_result = result if number == selected else None
        conn.execute("INSERT INTO job_attempts(workspace_id,job_id,project_id,attempt,status,error_code,retry_reason,started_at,finished_at,"
                     "retry_kind,reasoning_effort,error_ref,result_ref,stream_ref) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                     (scope.workspace, identity, project, number, "error" if uncertain else attempt["status"],
                      "worker_outcome_unknown" if uncertain else attempt["error_code"], attempt["retry_reason"],
                      _time(attempt["started_at"]), _time(attempt["finished_at"]), attempt["retry_kind"], attempt["reasoning_effort"],
                      Jsonb(error) if error else None, Jsonb(final_result) if final_result else None,
                      Jsonb(references[str(number)]) if str(number) in references else None))
        conn.execute("UPDATE jobs SET current_attempt=%s,version=%s,result_ref=%s WHERE workspace_id=%s AND id=%s",
                     (number, number - 1, Jsonb(final_result) if final_result else None, scope.workspace, identity))
        record(conn, scope, project, identity, "job.imported", {"legacy_ref": archive, "source_status": attempt["status"],
                                                               "running_outcome_unknown": uncertain})
    for retry in retries:
        trigger = blobs.put_json(_object(retry["trigger"]))
        recovery = {"workspace_id": scope.workspace, "project_id": project, "job_id": identity,
                    "id": uuid5(scope.workspace, f"legacy-planning-retry:{retry['retry_id']}"),
                    "attempt": retry["attempt"], "key": f"legacy:{retry['retry_id']}",
                    "digest": canonical_request_digest(retry), "retry_class": retry["retry_class"],
                    "trigger_ref": trigger, "reserved_at": _time(retry["retried_at"])}
        conn.execute("UPDATE jobs SET version=version+1 WHERE workspace_id=%s AND id=%s", (scope.workspace, identity))
        position = record(conn, scope, project, identity, "job.recovery_imported", {"recovery": plain(recovery)})
        conn.execute("INSERT INTO job_recoveries VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                     (scope.workspace, project, identity, recovery["id"], retry["attempt"], recovery["key"], recovery["digest"],
                      retry["retry_class"], Jsonb(trigger), recovery["reserved_at"], position))
    return archive
