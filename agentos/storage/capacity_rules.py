"""Shared native capacity policy checks for read-only previews and atomic claims."""

from agentos.admission import AdmissionController
from .database import StorageError


def policy(engine_cap, repository_cap):
    if any(type(cap) is not int or not 1 <= cap <= 1000 for cap in (engine_cap, repository_cap)):
        raise ValueError("storage.capacity_policy_invalid")


def requirements(conn, scope, project, host, payload, *, root=None):
    repository = payload.get("repository") or {}
    if not isinstance(repository, dict):
        raise StorageError("storage.capacity_mission_invalid")
    if conn.execute("SELECT 1 FROM checkouts WHERE workspace_id=%s AND project_id=%s AND host_id=%s AND root=%s",
                    (scope.workspace, project, host, repository.get("root") if root is None else root)).fetchone() is None:
        raise StorageError("storage.capacity_checkout_unbound")
    engine, paths = payload.get("engine") or "codex", payload.get("writable_paths") or []
    if (not isinstance(engine, str) or not engine or len(engine) > 256 or not isinstance(paths, list)
            or len(paths) > 1000 or any(not isinstance(path, str) or not path for path in paths)):
        raise StorageError("storage.capacity_mission_invalid")
    return engine, paths


def assess(active, *, mission_id, project, host, engine, paths, engine_cap, repository_cap):
    repository = [row for row in active if row["project_id"] == project]
    host_count = sum(row["engine_id"] == engine and row["host_id"] == host for row in active)
    blocker = holder = None
    if any(row["mission_id"] == mission_id for row in active):
        blocker = "storage.capacity_mission_already_held"
    for row in repository:
        other = row["writable_paths"]
        if blocker is None and (not paths or not other or AdmissionController._listed_path_overlap(
                paths, other, AdmissionController.PROTECTED_ADMISSION_PREFIXES)
                or AdmissionController._hot_file_overlap(paths, other)):
            blocker, holder = "storage.capacity_path_held", row["mission_id"]
    if blocker is None and len(repository) >= repository_cap:
        # The SQLite controller names the lowest holder id; so does this one.
        blocker, holder = "storage.capacity_repository_full", min(row["mission_id"] for row in repository)
    if blocker is None and host_count >= engine_cap:
        blocker = "storage.capacity_engine_full"
    return {"blocker": blocker, "holder": holder, "repository_occupancy": len(repository), "host_occupancy": host_count,
            "engine_occupancy": sum(row["engine_id"] == engine and row["host_id"] is not None for row in active),
            "repository_cap": repository_cap, "engine_cap": engine_cap, "host_id": str(host), "engine_id": engine}
