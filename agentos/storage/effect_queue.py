"""PostgreSQL persistence for the service's workflow-effect execution loop.

The caller supplies the same effect callbacks used by MissionService. This
adapter does not select a backend for the rest of that service.
"""

from agentos.ids import ulid
from agentos.workflow_effects import WorkflowEffectDriver
from .database import StorageError, skip_when_busy
from .effects import EffectStore
from .project_graph import ProjectGraph


class PostgresEffectQueue(WorkflowEffectDriver):
    def __init__(self, database, scope, project, **callbacks):
        super().__init__(ProjectGraph(database, scope, project), **callbacks)
        self.store = EffectStore(database)
        self.scope, self.project = scope, project

    def drive(self, *, transition_event_id=None, now=None, limit=WorkflowEffectDriver._WORKFLOW_EFFECT_BATCH_LIMIT):
        from .cooccurrence_recovery import automatic
        maximum = max(0, min(int(limit), self._WORKFLOW_EFFECT_BATCH_LIMIT))
        if not maximum:
            return []
        with self._drive_lock:
            reconciled = []
            with skip_when_busy():
                reconciled = automatic(self.graph, transition_event_id=transition_event_id)
            return reconciled + super().drive(transition_event_id=transition_event_id, now=now,
                                               limit=maximum - len(reconciled))

    def claim(self, *, transition_event_id=None, now=None):
        # Server time is authoritative; the driver's local clock never sets a lease.
        # A busy commit-order lock leaves the effect pending for the next tick.
        row = None
        with skip_when_busy():
            row = self.store.claim(self.scope, self.project, transition_event_id=transition_event_id,
                                   lease_seconds=self._WORKFLOW_EFFECT_LEASE_SECONDS)
        if row is None:
            return None
        return {**row, "effect_id": str(row["id"]), "claim_owner": str(row["claim_token"]),
                "claim_version": row["version"], "attempt_count": row["attempts"]}

    def renew(self, row, *, now=None):
        try:
            row["lease_until"] = self.store.renew(
                self.scope, self.project, row["id"], row["claim_token"],
                lease_seconds=self._WORKFLOW_EFFECT_LEASE_SECONDS)
        except StorageError as exc:
            raise self._error_type("workflow_effect.claim_lost", row["effect_id"]) from exc

    def complete(self, row, result):
        return self.store.delivered(self.scope, self.project, row["id"], row["claim_token"],
                                    ulid(), {"result": dict(result)})

    def release(self, row, exc, *, now=None):
        try:
            return self.store.interrupted(
                self.scope, self.project, row["id"], row["claim_token"], ulid(),
                {"error": str(getattr(exc, "code", type(exc).__name__))[:300]})
        except StorageError as failure:
            if str(failure) != "storage.effect_lease_lost":
                raise
            return None
