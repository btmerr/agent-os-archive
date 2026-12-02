"""Durable job attempts and lifecycle facts; no provider calls or automatic replay."""

from uuid import uuid4

from .database import StorageError, require_project, require_job_renewal
from .job_history import record


class JobStore:
    def __init__(self, database, blobs):
        self.database, self.blobs = database, blobs

    def accept(self, scope, project, *, job_id, kind, request, meta=None):
        with self.database.transaction(scope) as conn:
            return self.accept_locked(conn, scope, project, job_id=job_id, kind=kind, request=request, meta=meta)

    def accept_locked(self, conn, scope, project, *, job_id, kind, request, meta=None):
        from psycopg.types.json import Jsonb

        if (not isinstance(job_id, str) or not 1 <= len(job_id) <= 128 or not isinstance(kind, str) or not kind
                or not isinstance(request, dict) or meta is not None and not isinstance(meta, dict)):
            raise ValueError("storage.invalid_job")
        require_project(conn, scope, project, write=True)
        reference = self.blobs.put_json(request)  # durable bytes precede DB reference
        existing = conn.execute("SELECT project_id,request_ref,kind,meta FROM jobs WHERE workspace_id=%s AND id=%s",
                                (scope.workspace, job_id)).fetchone()
        if existing:
            if existing != {"project_id": project, "request_ref": reference, "kind": kind, "meta": meta or {}}:
                raise StorageError("storage.job_request_conflict")
            return
        association = ("conversation", request["conversation_id"]) if request.get("conversation_id") else (
            ("idea", request["idea_id"]) if request.get("idea_id") else (None, None))
        if kind == 'land':
            association = ('mission', request['binding']['mission_id'])
        if kind == 'browser_act':
            association = (request['association']['type'], request['association']['id'])
        if association[1] is not None and not isinstance(association[1], str):
            raise ValueError("storage.invalid_job_association")
        position = conn.execute("SELECT position FROM journal_heads WHERE workspace_id=%s", (scope.workspace,)).fetchone()["position"]
        conn.execute("INSERT INTO jobs(workspace_id,id,project_id,kind,request_ref,meta,version,"
                     "current_attempt,source_position,association_type,association_id) VALUES(%s,%s,%s,%s,%s,%s,0,1,%s,%s,%s)",
                     (scope.workspace, job_id, project, kind, Jsonb(reference), Jsonb(meta or {}), position, *association))
        conn.execute("INSERT INTO job_attempts(workspace_id,job_id,project_id,attempt,status) VALUES(%s,%s,%s,1,'queued')",
                     (scope.workspace, job_id, project))
        record(conn, scope, project, job_id, "job.accepted")

    def claim(self, scope, project, job_id, *, expected_version, lease_seconds=300, reasoning_effort=None):
        with self.database.transaction(scope) as conn:
            return self.claim_locked(conn, scope, project, job_id=job_id, expected_version=expected_version, lease_seconds=lease_seconds, reasoning_effort=reasoning_effort)

    def claim_locked(self, conn, scope, project, *, job_id, expected_version, lease_seconds=300, reasoning_effort=None):
        _effort(reasoning_effort)
        if type(expected_version) is not int or type(lease_seconds) is not int or not 1 <= lease_seconds <= 3600:
            raise ValueError("storage.invalid_job_claim")
        require_project(conn, scope, project, write=True)
        from .landing_continuation import require_due
        require_due(conn, scope, project, job_id)
        token = uuid4()
        job = conn.execute("UPDATE jobs SET version=version+1,claim_token=%s,"
                           "lease_until=clock_timestamp()+%s*interval '1 second' "
                           "WHERE workspace_id=%s AND project_id=%s AND id=%s AND EXISTS (SELECT 1 FROM job_current c "
                           "WHERE c.workspace_id=jobs.workspace_id AND c.id=jobs.id AND c.status='queued') "
                           "AND version=%s RETURNING *", (token, lease_seconds, scope.workspace,
                                                           project, job_id, expected_version)).fetchone()
        if job is None:
            raise StorageError("storage.job_claim_refused")
        conn.execute("UPDATE job_attempts SET status='running',started_at=clock_timestamp(),"
                     "reasoning_effort=coalesce(%s,reasoning_effort) WHERE workspace_id=%s "
                     "AND job_id=%s AND attempt=%s", (reasoning_effort, scope.workspace, job_id, job["current_attempt"]))
        record(conn, scope, project, job_id, "job.started")
        return {"token": token, "attempt": job["current_attempt"], "version": job["version"],
                "request": self.blobs.read_json(job["request_ref"])}

    def finish(self, scope, project, job_id, token, *, result=None, error_code=None, error_detail=None, stream=None):
        from psycopg.types.json import Jsonb

        if (result is None) == (error_code is None):
            raise ValueError("storage.job_result_or_error_required")
        if error_code is not None and (not isinstance(error_code, str) or not error_code.strip()):
            raise ValueError("storage.job_error_code_required")
        if error_code is None and error_detail is not None or stream is not None and not isinstance(stream, bytes):
            raise ValueError("storage.invalid_job_evidence")
        state = "done" if error_code is None else "error"
        with self.database.transaction(scope) as conn:
            require_project(conn, scope, project, write=True)
            continuation = None
            if result is not None:
                current = conn.execute('SELECT * FROM job_current WHERE workspace_id=%s AND project_id=%s AND id=%s',
                    (scope.workspace, project, job_id)).fetchone()
                if current and current['status'] == 'running' and current['claim_token'] == token:
                    from .landing_continuation import prepare
                    result, continuation = prepare(conn, scope, project, self.blobs, current, result)
                elif (current and current['kind'] == 'land' and current['status'] == state
                        and current['claim_token'] == token and current['result_ref']):
                    recorded = self.blobs.read_json(current['result_ref'])
                    if isinstance(recorded, dict) and {key: value for key, value in recorded.items()
                            if key != 'continuation'} == result:
                        result = recorded
            reference = self.blobs.put_json(result) if result is not None else None
            error_ref = self.blobs.put_json(error_detail) if error_detail is not None else None
            stream_ref = self.blobs.put(stream) if stream is not None else None
            prior = conn.execute("SELECT status,result_ref,claim_token,current_attempt FROM job_current "
                                 "WHERE workspace_id=%s AND project_id=%s AND id=%s",
                                 (scope.workspace, project, job_id)).fetchone()
            if prior and prior["status"] == state and prior["claim_token"] == token:
                evidence = conn.execute("SELECT error_code,error_ref,stream_ref FROM job_attempts WHERE workspace_id=%s "
                                           "AND job_id=%s AND attempt=%s",
                                           (scope.workspace, job_id, prior["current_attempt"])).fetchone()
                if (prior["result_ref"] == reference and evidence["error_code"] == error_code
                        and evidence["error_ref"] == error_ref and (stream_ref is None or evidence["stream_ref"] == stream_ref)):
                    return
                raise StorageError("storage.job_result_conflict")
            job = conn.execute("UPDATE jobs SET result_ref=%s,version=version+1 "
                               "WHERE workspace_id=%s AND project_id=%s AND id=%s AND claim_token=%s "
                               "AND EXISTS (SELECT 1 FROM job_current c WHERE c.workspace_id=jobs.workspace_id "
                               "AND c.id=jobs.id AND c.status='running') AND lease_until>clock_timestamp() RETURNING *",
                               (Jsonb(reference) if reference is not None else None,
                                scope.workspace, project, job_id, token)).fetchone()
            if job is None:
                raise StorageError("storage.job_lease_lost")
            conn.execute("UPDATE job_attempts SET status=%s,error_code=%s,error_ref=%s,result_ref=%s,"
                         "stream_ref=coalesce(%s,stream_ref),finished_at=clock_timestamp() "
                         "WHERE workspace_id=%s AND job_id=%s AND attempt=%s",
                         (state, error_code, Jsonb(error_ref) if error_ref is not None else None,
                          Jsonb(reference) if reference is not None else None,
                          Jsonb(stream_ref) if stream_ref is not None else None, scope.workspace, job_id, job["current_attempt"]))
            record(conn, scope, project, job_id, "job.finished")
            from .landing_continuation import enqueue
            enqueue(conn, scope, project, job_id, continuation)

    def renew(self, scope, project, job_id, token, *, lease_seconds=300):
        """Extend only the current unexpired worker; never resurrect a claim.

        A renewal observes the live lease; it is not a lifecycle fact. It
        updates the job's current row, advances its version and appends no
        journal fact, so it never waits for another job's journal commit.
        source_position stays the job's latest lifecycle fact.
        """
        if type(lease_seconds) is not int or not 1 <= lease_seconds <= 3600:
            raise ValueError("storage.invalid_job_claim")
        with self.database.transaction(scope) as conn:
            require_job_renewal(conn, scope, project)
            # Wait for a lifecycle writer of this job to commit first. The
            # renewal statement then reads its committed attempt status;
            # a recheck of a concurrently updated row would not.
            conn.execute("SELECT 1 FROM jobs WHERE workspace_id=%s AND project_id=%s AND id=%s FOR NO KEY UPDATE",
                         (scope.workspace, project, job_id))
            row = conn.execute(
                "UPDATE jobs SET version=version+1,lease_until=clock_timestamp()+%s*interval '1 second' "
                "WHERE workspace_id=%s AND project_id=%s AND id=%s AND claim_token=%s "
                "AND lease_until>clock_timestamp() AND EXISTS (SELECT 1 FROM job_current c "
                "WHERE c.workspace_id=jobs.workspace_id AND c.id=jobs.id AND c.status='running') "
                "RETURNING current_attempt,version,lease_until,source_position",
                (lease_seconds, scope.workspace, project, job_id, token)).fetchone()
            if row is None:
                raise StorageError("storage.job_lease_lost")
            return row

    def retry(self, scope, project, job_id, *, expected_version, reason, reconciliation=None, retry_kind="manual", reasoning_effort=None):
        _effort(reasoning_effort)
        if type(expected_version) is not int or not isinstance(reason, str) or not reason.strip():
            raise ValueError("storage.job_retry_reason_required")
        if retry_kind not in {"manual", "auto"}:
            raise ValueError("storage.invalid_job_retry_kind")
        with self.database.transaction(scope) as conn:
            require_project(conn, scope, project, write=True)
            prior = conn.execute("SELECT a.error_code FROM jobs j JOIN job_attempts a ON "
                                 "a.workspace_id=j.workspace_id AND a.job_id=j.id AND a.attempt=j.current_attempt "
                                 "WHERE j.workspace_id=%s AND j.project_id=%s AND j.id=%s",
                                 (scope.workspace, project, job_id)).fetchone()
            if prior and prior["error_code"] == "worker_outcome_unknown":
                if not isinstance(reconciliation, dict) or reconciliation.get("safe_to_retry") is not True or not reconciliation.get("evidence"):
                    raise StorageError("storage.job_reconciliation_required")
            job = conn.execute("UPDATE jobs SET version=version+1,current_attempt=current_attempt+1,"
                               "claim_token=NULL,lease_until=NULL,result_ref=NULL WHERE workspace_id=%s AND project_id=%s "
                               "AND id=%s AND version=%s AND EXISTS (SELECT 1 FROM job_current c "
                               "WHERE c.workspace_id=jobs.workspace_id AND c.id=jobs.id AND c.status='error') RETURNING *",
                               (scope.workspace, project, job_id, expected_version)).fetchone()
            if job is None:
                raise StorageError("storage.job_retry_refused")
            conn.execute("INSERT INTO job_attempts(workspace_id,job_id,project_id,attempt,status,retry_reason,retry_kind,reasoning_effort) "
                         "VALUES(%s,%s,%s,%s,'queued',%s,%s,%s)",
                         (scope.workspace, job_id, project, job["current_attempt"], reason, retry_kind, reasoning_effort))
            record(conn, scope, project, job_id, "job.retried", {"reconciliation": reconciliation})

    def expire(self, scope, project, *, limit=100):
        """Fence expired workers; record uncertainty without resubmitting work."""
        from .database import writer_snapshot
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError("storage.invalid_page_size")
        with writer_snapshot(self.database, scope, project) as conn:
            jobs = conn.execute("SELECT id FROM job_current WHERE workspace_id=%s AND project_id=%s "
                                "AND status='running' AND lease_until<=clock_timestamp() "
                                "ORDER BY id LIMIT %s", (scope.workspace, project, limit)).fetchall()
        if not jobs:
            return 0
        with self.database.transaction(scope) as conn:
            require_project(conn, scope, project, write=True)
            expired = 0
            for item in jobs:
                job = conn.execute("UPDATE jobs SET version=version+1,claim_token=NULL "
                    "WHERE workspace_id=%s AND project_id=%s AND id=%s AND lease_until<=clock_timestamp() "
                    "AND EXISTS (SELECT 1 FROM job_attempts a WHERE a.workspace_id=jobs.workspace_id "
                    "AND a.job_id=jobs.id AND a.attempt=jobs.current_attempt AND a.status='running') RETURNING *",
                    (scope.workspace, project, item["id"])).fetchone()
                if job is None:
                    continue
                conn.execute("UPDATE job_attempts SET status='error',error_code='worker_outcome_unknown',"
                             "finished_at=clock_timestamp() WHERE workspace_id=%s AND job_id=%s AND attempt=%s",
                             (scope.workspace, job["id"], job["current_attempt"]))
                record(conn, scope, project, job["id"], "job.expired")
                expired += 1
            return expired

    def get(self, scope, project, job_id, *, after_attempt=0, attempt_limit=50):
        if type(after_attempt) is not int or after_attempt < 0 or type(attempt_limit) is not int or not 1 <= attempt_limit <= 100:
            raise ValueError("storage.invalid_page_size")
        with self.database.transaction(scope, snapshot=True) as conn:
            require_project(conn, scope, project)
            job = conn.execute("SELECT * FROM job_current WHERE workspace_id=%s AND project_id=%s AND id=%s",
                               (scope.workspace, project, job_id)).fetchone()
            if job is None:
                return None
            attempts = conn.execute("SELECT * FROM job_attempts WHERE workspace_id=%s AND job_id=%s "
                                    "AND attempt>%s ORDER BY attempt LIMIT %s",
                                    (scope.workspace, job_id, after_attempt, attempt_limit + 1)).fetchall()
            job["attempts"] = attempts[:attempt_limit]
            job["next_attempt"] = attempts[attempt_limit - 1]["attempt"] if len(attempts) > attempt_limit else None
            return job


def _effort(value):
    if value is not None and (not isinstance(value, str) or not value.strip() or len(value) > 64):
        raise ValueError("storage.invalid_reasoning_effort")
