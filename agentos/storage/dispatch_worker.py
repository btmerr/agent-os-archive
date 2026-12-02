"""Renew one native dispatch right around an explicit trusted launch callback.

The callback must register the exact reserved Run through the supplied guarded
graph. This driver does not authorize a Mission, choose policy or placement,
enable a service backend, retry a launch, or infer that a failed call did nothing.
"""

from uuid import UUID

from .capacity import CapacityStore
from .database import StorageError
from .worker_lease import WorkerLease


class DispatchWorker:
    def __init__(self, graph, *, host, launch, lease_seconds=60, capacity_store=None):
        CapacityStore._duration(lease_seconds)
        if not callable(launch):
            raise ValueError("storage.dispatch_handler_required")
        self.store = capacity_store if capacity_store is not None else CapacityStore(graph, host=host)
        if self.store.graph is not graph or self.store.host != host:
            raise StorageError("storage.dispatch_store_mismatch")
        self.launch, self.lease_seconds = launch, lease_seconds

    def run(self, mission_id, *, expected_workflow_version, engine_cap, repository_cap, placement=None):
        reservation, _ = self.store.reservations.reserve(mission_id, expected_workflow_version, owner="native-dispatch-worker")
        identity = reservation["reservation_id"]
        claim = self.store.claim(identity, engine_cap=engine_cap, repository_cap=repository_cap,
                                 lease_seconds=self.lease_seconds, placement=placement)
        token = UUID(claim["token"])
        lease = WorkerLease(pulse=lambda: self.store.renew(identity, token, lease_seconds=self.lease_seconds),
                            seconds=self.lease_seconds, name=f"dispatch-lease-{identity}",
                            stop_error="storage.dispatch_lease_worker_not_stopped")
        try:
            self.store.begin(identity, token)
            bound = self.store.dispatch_graph(identity, token)
            lease.pulse()
            lease.start()
            self.launch(bound, dict(reservation))
            lease.stop()
            lease.check()
            self.store.renew(identity, token, lease_seconds=self.lease_seconds)
            transferred = self.store.transfer_to_run(identity, token)
            return {"mission_id": mission_id, "run_id": reservation["run_id"],
                    "reservation_id": identity, "claim": transferred}
        except Exception as exc:
            lease.stop()
            # A callback may have reached a provider or registered a Run before
            # failing. Retain occupancy and fence writes; never retry it here.
            code = (str(exc) if isinstance(exc, StorageError) else str(getattr(exc, "code", type(exc).__name__)))[:160] or "dispatch_failed"
            try:
                self.store.interrupt_dispatch(identity, token, code=code)
            except StorageError:
                # A cancellation, restore or another recorded outcome wins.
                # Only a still-unused claim may be released without evidence.
                try:
                    self.store.release_unused(identity, token)
                except StorageError:
                    pass
            raise
        finally:
            lease.stop()
