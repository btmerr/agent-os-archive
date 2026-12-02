"""Exact job and selected-attempt facts; cold comparison never dispatches work."""

from datetime import datetime, timezone
import json
from uuid import UUID

from .database import StorageError
from .journal import append


def plain(row):
    return {key: value.astimezone(timezone.utc).isoformat() if isinstance(value, datetime)
            else str(value) if isinstance(value, UUID) else value for key, value in row.items()}


def verify_artifacts(conn, workspace, blobs):
    """Verify all historical snapshots, including streams replaced by later ones."""
    seen = set()
    unavailable = 0
    with conn.cursor(name="job_history_artifacts") as cursor:
        cursor.execute("SELECT body FROM agentos.journal WHERE workspace_id=%s AND kind LIKE 'job.%%' ORDER BY position", (workspace,))
        for (raw,) in cursor:
            payload = json.loads(bytes(raw))["payload"]
            job, attempt = payload.get("job", payload), payload.get("attempt_row", {})
            references = [job.get(field) for field in ("request_ref", "result_ref")]
            references.extend(attempt.get(field) for field in ("result_ref", "error_ref", "stream_ref"))
            references.append(payload.get("detail", {}).get("recovery", {}).get("trigger_ref"))
            references.append(payload.get("detail", {}).get("legacy_ref"))
            for reference in references:
                if reference is not None:
                    key = (reference["sha256"], reference["bytes"])
                    if key not in seen:
                        body = blobs.read(reference)
                        seen.add(key)
                        if reference == payload.get("detail", {}).get("legacy_ref"):
                            archive = json.loads(body)
                            if archive.get("schema") != "agentos.legacy-planning-job.v1":
                                raise StorageError("storage.legacy_job_archive_invalid")
                            for stream in archive["streams"].values():
                                if "unavailable" in stream:
                                    unavailable += 1
                                else:
                                    references.append(stream)
    return {"verified": len(seen), "known_unavailable_streams": unavailable}


def record(conn, scope, project, job_id, kind, detail=None):
    job = conn.execute("SELECT * FROM job_current WHERE workspace_id=%s AND id=%s", (scope.workspace, job_id)).fetchone()
    attempt = conn.execute("SELECT * FROM job_attempts WHERE workspace_id=%s AND job_id=%s AND attempt=%s",
                           (scope.workspace, job_id, job["current_attempt"])).fetchone()
    body = plain(job)
    body.pop("source_position")
    position = append(conn, scope, project, stream=f"job:{job_id}", version=job["version"], kind=kind,
                      payload={"schema": "agentos.job-history.v1", "job_id": job_id, "attempt": job["current_attempt"],
                               "job": body, "attempt_row": plain(attempt), "detail": detail or {}})
    conn.execute("UPDATE jobs SET source_position=%s WHERE workspace_id=%s AND id=%s", (position, scope.workspace, job_id))
    return position


def renewed_since(recorded, payload):
    """Whether journal-free lease renewals explain a version gap after ``recorded``.

    A renewal advances only a running attempt's version and lease. The next
    fact must keep that attempt and either keep its claim or clear it.
    """
    job, attempt = recorded.get("job") or {}, recorded.get("attempt_row") or {}
    claim = (payload.get("job") or {}).get("claim_token")
    return (recorded.get("schema") == payload.get("schema") == "agentos.job-history.v1"
            and attempt.get("status") == "running" and job.get("claim_token") is not None
            and payload.get("attempt") == recorded.get("attempt") and claim in (None, job["claim_token"]))


def _lease_observed(recorded, actual):
    """The current row differs from its last fact only by later lease renewals."""
    if recorded is None or actual is None or recorded["status"] != "running" or recorded["claim_token"] is None:
        return False
    fields = {"version", "lease_until"}
    return (actual["version"] > recorded["version"] and actual["lease_until"] is not None
            and {k: v for k, v in recorded.items() if k not in fields} == {k: v for k, v in actual.items() if k not in fields})


def comparison(conn, workspace):
    """Caller owns a stable admin snapshot. Pre-history rows stay explicitly uncovered.

    Lease renewals append no fact: a running attempt's current version and
    lease may be later than its last fact, and its next fact may skip them.
    """
    from psycopg.rows import dict_row

    jobs, attempts, recoveries, versions, incomplete, last = {}, {}, {}, {}, set(), {}
    with conn.cursor(name="job_history_replay") as cursor:
        cursor.execute("SELECT stream,version,position,body FROM agentos.journal WHERE workspace_id=%s "
                       "AND kind LIKE 'job.%%' ORDER BY position", (workspace,))
        for stream, version, position, raw in cursor:
            envelope = json.loads(bytes(raw))
            payload = envelope["payload"]
            job_id = payload["job_id"]
            expected = versions.get(job_id, -1) + 1
            if stream != f"job:{job_id}" or version < expected or version > expected and not renewed_since(
                    last.get(job_id, {}), payload):
                raise StorageError("storage.job_history_version_gap")
            versions[job_id], last[job_id] = version, payload
            if payload.get("schema") != "agentos.job-history.v1":
                incomplete.add(job_id)
                continue
            job, attempt = payload["job"], payload["attempt_row"]
            if (job["id"] != job_id or job["version"] != version or attempt["job_id"] != job_id
                    or attempt["attempt"] != job["current_attempt"] or attempt["status"] != job["status"]
                    or job["workspace_id"] != str(workspace) or attempt["workspace_id"] != str(workspace)
                    or job["project_id"] != attempt["project_id"]):
                raise StorageError("storage.job_history_identity_mismatch")
            jobs[job_id] = {**job, "source_position": position}
            attempts[(job_id, attempt["attempt"])] = attempt
            recovery = payload.get("detail", {}).get("recovery")
            if recovery is not None:
                expected_attempt = ((job_id, recovery["attempt"]) in attempts if envelope["kind"] == "job.recovery_imported"
                                    else recovery["attempt"] == attempt["attempt"])
                if (recovery["job_id"] != job_id or not expected_attempt
                        or recovery["project_id"] != job["project_id"] or recovery["workspace_id"] != str(workspace)
                        or recovery["id"] in recoveries):
                    raise StorageError("storage.recovery_history_identity_mismatch")
                recoveries[recovery["id"]] = {**recovery, "source_position": position}
    with conn.cursor(row_factory=dict_row) as cursor:
        actual_jobs = {row["id"]: plain(row) for row in cursor.execute("SELECT * FROM agentos.job_current WHERE workspace_id=%s", (workspace,))}
        actual_attempts = {(row["job_id"], row["attempt"]): plain(row) for row in cursor.execute(
            "SELECT * FROM agentos.job_attempts WHERE workspace_id=%s", (workspace,))}
        actual_recoveries = {str(row["id"]): plain(row) for row in cursor.execute(
            "SELECT * FROM agentos.job_recoveries WHERE workspace_id=%s", (workspace,))}
    uncovered = sorted(incomplete | (actual_jobs.keys() - jobs.keys()))
    renewed = {key for key in jobs.keys() & actual_jobs.keys() if _lease_observed(jobs[key], actual_jobs[key])}
    job_drift = sorted(key for key in jobs.keys() | actual_jobs.keys() if key not in uncovered
                       and key not in renewed and jobs.get(key) != actual_jobs.get(key))
    attempt_drift = sorted(key for key in attempts.keys() | actual_attempts.keys()
                           if key[0] not in uncovered and attempts.get(key) != actual_attempts.get(key))
    recovery_drift = sorted(key for key in recoveries.keys() | actual_recoveries.keys() if recoveries.get(key) != actual_recoveries.get(key))
    return {"equal": not uncovered and not job_drift and not attempt_drift and not recovery_drift, "uncovered_jobs": uncovered,
            "mismatched_jobs": job_drift, "mismatched_attempts": attempt_drift, "jobs": len(actual_jobs),
            "attempts": len(actual_attempts), "recoveries": len(actual_recoveries), "mismatched_recoveries": recovery_drift,
            "lease_renewed_jobs": len(renewed)}
