"""Durable execution records for server-mediated Oracle planning turns."""

from __future__ import annotations

import ast
import json
from pathlib import Path
import threading

from ..engine_quota import classify_engine_quota
# storage.job_service imports these two from here at call time, so tests and
# proofs patch them on this module.
from ..goal_acceptance import run_goal_acceptance  # noqa: F401
from ..git_inspection import refresh_canonical_checkout  # noqa: F401

PERMANENTLY_INVALID_ERRORS = frozenset((
    "queued_idea.not_found", "queued_idea.already_planned",
    "planning.amendment_stale",
))
PERMANENT_FAILURE_RETENTION_SECONDS = 24 * 60 * 60


# The retired SQLite planning-job registry. The job import proof builds a
# legacy source with it; storage.job_import reads _FINAL_JOB_COLUMNS.
_DDL = """
CREATE TABLE IF NOT EXISTS planning_jobs (
  job_id TEXT PRIMARY KEY,
  kind TEXT NOT NULL,
  request_json TEXT NOT NULL,
  meta_json TEXT NOT NULL,
  accepted_at REAL NOT NULL,
  stream_path TEXT,
  result_json TEXT,
  association_type TEXT,
  association_id TEXT,
  dismissed_at REAL,
  refresh_from_commit TEXT,
  refresh_to_commit TEXT,
  current_attempt INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS planning_job_attempts (
  job_id TEXT NOT NULL,
  attempt INTEGER NOT NULL,
  status TEXT NOT NULL,
  started_at REAL,
  finished_at REAL,
  error_code TEXT,
  error_detail TEXT,
  retry_kind TEXT,
  retry_reason TEXT,
  reasoning_effort TEXT,
  PRIMARY KEY(job_id, attempt)
);
CREATE TABLE IF NOT EXISTS planning_job_retries (
  retry_id INTEGER PRIMARY KEY AUTOINCREMENT,
  job_id TEXT NOT NULL,
  attempt INTEGER NOT NULL,
  retry_class TEXT NOT NULL,
  trigger TEXT NOT NULL,
  retried_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS planning_jobs_current_attempt
  ON planning_jobs(current_attempt);
CREATE INDEX IF NOT EXISTS planning_job_attempts_status_job_attempt
  ON planning_job_attempts(status, job_id, attempt);
CREATE INDEX IF NOT EXISTS planning_job_retries_job_retry
  ON planning_job_retries(job_id, retry_id);
"""

_FINAL_JOB_COLUMNS = (
    "job_id", "kind", "request_json", "meta_json", "accepted_at",
    "stream_path", "result_json", "association_type", "association_id",
    "dismissed_at", "refresh_from_commit", "refresh_to_commit",
    "current_attempt",
)

# Projections are read by the cockpit and by API clients. Failed calls expose
# their retained stream path as an evidence pointer; caller-supplied meta is
# still narrowed to this allowlist so a stray key can never leak outward.
_META_DISPLAY_KEYS = (
    "idea", "idea_id", "engine", "engine_mix", "actor", "conversation_id",
    "source_kind", "submitted_text",
)


def _detail_blocks_base_freshness(detail: str) -> bool:
    """True only for a PARSED structured check list carrying a blocking
    base_freshness entry. Fail closed: a truncated or malformed detail that
    merely contains the id text never counts — a substring coincidence must
    not trigger the snapshot-refresh retry path."""
    try:
        checks = ast.literal_eval(detail)
    except (SyntaxError, ValueError):
        return False
    if not isinstance(checks, list):
        return False
    return any(
        isinstance(check, dict)
        and check.get("id") == "base_freshness"
        and check.get("severity") == "blocking"
        for check in checks)


class Jobs:
    """Planning queue entry point; every bound queue is the native ServiceJobs.

    ``Jobs()`` without a service is an unbound placeholder that ``bind``
    replaces. ServiceJobs reuses ``start``, ``close`` and
    ``_record_planning_quota_signal`` from this class.
    """

    def __new__(cls, service=None):
        if service is not None:
            from ..storage.service_jobs import ServiceJobs
            return ServiceJobs(service)
        return super().__new__(cls)

    def __init__(self, service=None) -> None:
        self.service = None
        self.graph = None
        self._launch_lock = threading.RLock()
        self._workers: set[threading.Thread] = set()
        self._closed = False

    def bind(self, service):
        from ..storage.service_jobs import ServiceJobs
        return ServiceJobs(service)

    def start(self, target, *, kind: str, meta: dict,
              stream_dir: Path | None = None, launch: bool = True, **kwargs) -> str:
        """Compatibility entry point; the callable is represented by job kind."""
        mapped = "new_idea" if getattr(target, "__name__", "") == "new_idea" else (
            "plan_queued_idea" if getattr(target, "__name__", "") == "plan_queued_idea"
            else "reply")
        return self.submit(kind=mapped if kind == "planning" else kind,
                           request=kwargs, meta=meta, stream_dir=stream_dir,
                           launch=launch)

    def close(self) -> None:
        """Stop accepting work and join every worker before graph teardown."""
        current = threading.current_thread()
        with self._launch_lock:
            self._closed = True
            workers = tuple(self._workers)
        if current in workers:
            raise RuntimeError("Jobs.close cannot run from a planning worker")
        for worker in workers:
            worker.join()
        with self._launch_lock:
            unfinished = [worker.name for worker in self._workers
                          if worker.is_alive()]
        if unfinished:
            raise RuntimeError(
                "planning workers did not stop: " + ",".join(unfinished))

    def _record_planning_quota_signal(
        self, request: dict, meta_json: str, error_text: str,
    ) -> None:
        """Surface a provider-capacity fact from a failed planning turn,
        classified through the same execution-source taxonomy the service
        uses for run outcomes so it records through the same durable
        lineage. The engine comes from the job's own request (present for
        new_idea/plan_queued_idea); jobs whose request omits it (reply) fall
        back to the job's recorded meta engine. No engine, no guess: silently
        skipped rather than misattributing the signal.
        """
        if self.service is None:
            return
        engine = str(request.get("engine") or "").strip()
        if not engine:
            try:
                meta = json.loads(meta_json)
            except (TypeError, ValueError):
                meta = {}
            engine = str(meta.get("engine") or "").strip()
        if not engine:
            return
        observation = classify_engine_quota(
            engine, succeeded=False, exit_code=None, stderr_tail=error_text,
            source="execution",
        )
        if observation is None:
            return
        self.service._record_quota_observation(observation)
