"""Fenced planning evidence and dismissal, independent of the provider runner."""

import hashlib
import re

from .commands import execute
from .database import StorageError
from .job_history import record


def require_running(conn, scope, project, job_id, token):
    row = conn.execute("SELECT * FROM job_current WHERE workspace_id=%s AND project_id=%s AND id=%s "
                       "AND status='running' AND claim_token=%s AND lease_until>clock_timestamp()",
                       (scope.workspace, project, job_id, token)).fetchone()
    if row is None:
        raise StorageError("storage.job_lease_lost")
    return row


class JobDetails:
    def __init__(self, database, blobs):
        self.database, self.blobs = database, blobs

    def _changed(self, conn, scope, project, job_id, kind):
        version = conn.execute("UPDATE jobs SET version=version+1 WHERE workspace_id=%s AND id=%s RETURNING version",
                               (scope.workspace, job_id)).fetchone()["version"]
        position = record(conn, scope, project, job_id, kind)
        return {"job_id": job_id, "version": version, "source_position": position}

    def stream(self, scope, project, job_id, token, body, *, key):
        """Record a durable transcript snapshot, not a writable host-path pointer."""
        from psycopg.types.json import Jsonb

        if not isinstance(body, bytes):
            raise ValueError("storage.job_stream_requires_bytes")
        payload = {"job_id": job_id, "token": str(token), "sha256": hashlib.sha256(body).hexdigest()}

        def mutate(conn):
            job = require_running(conn, scope, project, job_id, token)
            reference = self.blobs.put(body)
            conn.execute("UPDATE job_attempts SET stream_ref=%s WHERE workspace_id=%s AND job_id=%s AND attempt=%s",
                         (Jsonb(reference), scope.workspace, job_id, job["current_attempt"]))
            return self._changed(conn, scope, project, job_id, "job.stream_recorded")

        return execute(self.database, scope, project, "job.stream", key, payload, mutate)

    def refreshed(self, scope, project, job_id, token, *, from_commit, to_commit, key):
        """Record an already-observed checkout refresh; this never runs Git."""
        if any(not isinstance(value, str) or not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", value)
               for value in (from_commit, to_commit)):
            raise ValueError("storage.job_commit_required")
        payload = {"job_id": job_id, "token": str(token), "from_commit": from_commit, "to_commit": to_commit}

        def mutate(conn):
            require_running(conn, scope, project, job_id, token)
            conn.execute("UPDATE jobs SET refresh_from_commit=%s,refresh_to_commit=%s WHERE workspace_id=%s AND id=%s",
                         (from_commit, to_commit, scope.workspace, job_id))
            return self._changed(conn, scope, project, job_id, "job.refresh_recorded")

        return execute(self.database, scope, project, "job.refresh", key, payload, mutate)

    def dismiss(self, scope, project, job_id, *, expected_version, key, obsolete=False):
        """Dismiss a failed job. ``obsolete`` means the caller proved the job can
        never run again, so any error code qualifies; the job must still fail."""
        from agentos.oracle.jobs import PERMANENTLY_INVALID_ERRORS

        if type(expected_version) is not int or expected_version < 0:
            raise ValueError("storage.invalid_job_version")

        def mutate(conn):
            job = conn.execute("SELECT j.*,a.error_code FROM job_current j JOIN job_attempts a "
                               "ON a.workspace_id=j.workspace_id AND a.job_id=j.id AND a.attempt=j.current_attempt "
                               "WHERE j.workspace_id=%s AND j.project_id=%s AND j.id=%s",
                               (scope.workspace, project, job_id)).fetchone()
            if (job is None or job["version"] != expected_version or job["status"] != "error"
                    or not obsolete and job["error_code"] not in PERMANENTLY_INVALID_ERRORS):
                raise StorageError("storage.job_dismissal_ineligible")
            if job["dismissed_at"] is not None:
                return {"job_id": job_id, "version": job["version"], "source_position": job["source_position"]}
            conn.execute("UPDATE jobs SET dismissed_at=clock_timestamp() WHERE workspace_id=%s AND id=%s",
                         (scope.workspace, job_id))
            return self._changed(conn, scope, project, job_id, "job.dismissed")

        return execute(self.database, scope, project, "job.dismiss", key,
                       {"job_id": job_id, "expected_version": expected_version}, mutate)
