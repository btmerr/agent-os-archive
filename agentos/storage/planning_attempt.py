"""Attempt-bound graph access for trusted native planning workers.

Every transaction checks the live claim before work and before commit. This
fences graph and service writes after expiry, completion or restore; it cannot
cancel an external provider call already in progress.
"""

from agentos.ids import ulid
from .database import StorageError, require_project, FencedDatabase
from .job_details import require_running
from .job_recoveries import JobRecoveries
from .jobs import JobStore


class PlanningAttempt:
    def __init__(self, database, blobs, scope, project, job_id, token):
        self.database, self.blobs = database, blobs
        self.scope, self.project, self.job_id, self.token = scope, project, job_id, token
        with database.transaction(scope) as conn:
            require_project(conn, scope, project)
            require_running(conn, scope, project, job_id, token)

    def graph(self):
        from .project_graph import ProjectGraph
        database = FencedDatabase(self.database, self.scope, self.project,
            identity=(self.job_id, str(self.token)), scope_error="storage.planning_attempt_mismatch",
            validate=lambda conn: require_running(conn, self.scope, self.project, self.job_id, self.token), read_only_validation=True)
        return ProjectGraph(database, self.scope, self.project, planning_attempt=self, blobs=self.blobs)

    def renew(self, *, lease_seconds=300):
        return JobStore(self.database, self.blobs).renew(self.scope, self.project, self.job_id,
                                                       self.token, lease_seconds=lease_seconds)

    def reserve_retry(self, job_id, retry_class, trigger, *, limit=1):
        if job_id != self.job_id:
            raise StorageError("storage.planning_attempt_mismatch")
        return JobRecoveries(self.database, self.blobs).reserve(self.scope, self.project, job_id,
            self.token, retry_class=retry_class, trigger=trigger, key=ulid(), limit=limit)
