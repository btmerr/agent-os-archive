"""Apply service placement and capacity policy without issuing launch grants."""

from agentos.repo_identity import RepositoryIdentityError
from .database import StorageError


def assessment(controller, record, *, mission_id, payload, engine_id, run_or_attempt_id):
    store = controller._capacity_store
    fields = {"mission_id": mission_id, "engine_id": engine_id, "run_or_attempt_id": run_or_attempt_id,
              "repository_identity": str(store.graph.project), "eligible_placements": []}
    unavailable = "queued: native capacity admission is not configured"
    try:
        repository = payload.get("repository") or {}
        identity = controller.canonical_repository_identity(repository)
        engine_cap = controller._engine_slot_cap(engine_id, record_degradation=False)
        repository_cap = controller._repo_slot_cap(repository, identity=identity)
        observed = store.preview(mission_id, engine_cap=engine_cap, repository_cap=repository_cap)
        if observed["engine_id"] != engine_id:
            raise StorageError("storage.capacity_engine_mismatch")
    except (StorageError, RepositoryIdentityError, ValueError) as exc:
        code = str(exc) if isinstance(exc, StorageError) else str(getattr(exc, "code", type(exc).__name__))
        return record(f"{unavailable} ({code})", {}, **fields)
    # A held slot names its holder, in the SQLite controller's wording.
    held = f" held by {observed['holder']}" if observed.get("holder") else ""
    blockers = {
        "storage.capacity_engine_full": f"queued: engine {engine_id} at capacity ({engine_cap})",
        "storage.capacity_repository_full": f"queued: repo concurrency cap ({repository_cap}){held}",
        "storage.capacity_path_held": f"queued: writable-path lease{held or ' held'}",
        "storage.capacity_mission_already_held": "queued: native launch claim already held",
    }
    blocker = blockers.get(observed["blocker"], unavailable) if observed["blocker"] else (
        controller._placement_blocker(payload) if controller._placement_blocker is not None else unavailable)
    if blocker is None:
        # The SQLite path checks the drain after capacity; the PostgreSQL core skipped it (2026-11-14).
        blocker = controller._release_drain_blocker()
    if blocker is None:
        fields["eligible_placements"] = [{"engine": engine_id, "host": "local"}]
    return record(blocker, {}, **fields, repository_cap=repository_cap,
        engine_caps={engine_id: engine_cap}, host_caps={observed["host_id"]: engine_cap},
        repository_occupancy=observed["repository_occupancy"], engine_occupancy=observed["engine_occupancy"],
        host_occupancy={observed["host_id"]: observed["host_occupancy"]})
