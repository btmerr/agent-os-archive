"""Fenced, bounded recovery reservations. This module never performs recovery."""

from uuid import uuid4

from agentos.idempotency import canonical_request_digest
from .database import StorageError, require_project
from .job_details import require_running
from .job_history import plain, record


class JobRecoveries:
    def __init__(self, database, blobs):
        self.database, self.blobs = database, blobs

    def reserve(self, scope, project, job_id, token, *, retry_class, trigger, key, limit=1):
        """Consume a slot once, across attempts. A retry never gets another go.

        The trusted caller supplies its configured class limit. A lost response
        consumes the slot: it is not evidence that the recovery never ran.
        """
        from psycopg.types.json import Jsonb

        if (type(limit) is not int or not 1 <= limit <= 100 or not isinstance(trigger, dict)
                or not isinstance(retry_class, str) or not 1 <= len(retry_class) <= 100
                or not isinstance(key, str) or not 1 <= len(key) <= 200):
            raise ValueError("storage.invalid_recovery_reservation")
        digest = canonical_request_digest({"token": str(token), "class": retry_class, "trigger": trigger, "limit": limit})
        with self.database.transaction(scope) as conn:
            require_project(conn, scope, project, write=True)
            job = require_running(conn, scope, project, job_id, token)
            previous = conn.execute("SELECT digest FROM job_recoveries WHERE workspace_id=%s AND job_id=%s AND key=%s",
                                    (scope.workspace, job_id, key)).fetchone()
            if previous:
                if previous["digest"] != digest:
                    raise StorageError("storage.recovery_request_conflict")
                return False
            used = conn.execute("SELECT count(*) AS n FROM job_recoveries WHERE workspace_id=%s AND job_id=%s AND retry_class=%s",
                                (scope.workspace, job_id, retry_class)).fetchone()["n"]
            if used >= limit:
                return False
            identity = uuid4()
            reference = self.blobs.put_json(trigger)
            conn.execute("UPDATE jobs SET version=version+1 WHERE workspace_id=%s AND id=%s", (scope.workspace, job_id))
            reserved_at = conn.execute("SELECT clock_timestamp() AS now").fetchone()["now"]
            recovery = {"workspace_id": scope.workspace, "project_id": project, "job_id": job_id,
                        "id": identity, "attempt": job["current_attempt"], "key": key, "digest": digest,
                        "retry_class": retry_class, "trigger_ref": reference, "reserved_at": reserved_at}
            recorded = record(conn, scope, project, job_id, "job.recovery_reserved", {"recovery": plain(recovery)})
            conn.execute("INSERT INTO job_recoveries VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                         (scope.workspace, project, job_id, identity, job["current_attempt"], key, digest,
                          retry_class, Jsonb(reference), reserved_at, recorded))
            return True

    def page(self, scope, project, job_id, *, after=0, limit=50):
        if type(after) is not int or after < 0 or type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("storage.invalid_page_size")
        with self.database.transaction(scope, snapshot=True) as conn:
            require_project(conn, scope, project)
            rows = conn.execute("SELECT * FROM job_recoveries WHERE workspace_id=%s AND project_id=%s AND job_id=%s "
                                "AND source_position>%s ORDER BY source_position LIMIT %s",
                                (scope.workspace, project, job_id, after, limit + 1)).fetchall()
            return {"items": rows[:limit], "next_after": rows[limit - 1]["source_position"] if len(rows) > limit else None}
