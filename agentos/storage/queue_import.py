"""Import closed queue ledgers without admission, notification, or execution."""

from datetime import datetime, timezone
import re

from agentos.postgres_import import _private_snapshot
from agentos.queue_history import comparison as source_comparison
from .database import StorageError, require_project
from .journal import append, envelopes
from .queue import comparison


def normalized(row):
    """Keep the instant and interval; archive the original timestamp separately."""
    if (set(row) != {"mission_id", "entered_at", "interval"}
            or not isinstance(row["mission_id"], str) or not row["mission_id"]
            or type(row["interval"]) is not int or not 0 <= row["interval"] < 2**63):
        raise StorageError("storage.legacy_queue_row_invalid")
    at = row["entered_at"]
    if at is not None:
        if (not isinstance(at, str) or row["interval"] == 0 or not re.fullmatch(
                r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)", at)):
            raise StorageError("storage.legacy_queue_time_invalid")
        try:
            at = datetime.fromisoformat(at).astimezone(timezone.utc).isoformat()
        except (ValueError, OverflowError) as exc:
            raise StorageError("storage.legacy_queue_time_invalid") from exc
    return {**row, "entered_at": at}


def import_queue(conn, snapshot, scope, *, mission_projects, blobs):
    """Admin-only, atomic adoption into an empty queue domain.

    Missions must already exist in their explicit target projects with matching
    graph digests. Existing workflow authority is never changed. Missing source
    lifecycle history is reported, not fabricated as historical entry events.
    """
    from psycopg.rows import dict_row

    with _private_snapshot(snapshot) as graph, conn.transaction():
        if not graph.verify_integrity()["healthy"]:
            raise StorageError("storage.legacy_queue_graph_unhealthy")
        source = graph.operational()
        if {row["name"] for row in source.execute("PRAGMA table_info(mission_queue)")} != {"mission_id", "entered_at", "interval"}:
            raise StorageError("storage.legacy_queue_schema_mismatch")
        coverage = source_comparison(source)
        if coverage["mismatched_rows"]:
            raise StorageError("storage.legacy_queue_history_mismatch")
        uncovered = set(coverage["uncovered_legacy_rows"])
        rows = [dict(row) for row in source.execute("SELECT * FROM mission_queue ORDER BY mission_id")]
        if set(mission_projects) != {row["mission_id"] for row in rows}:
            raise StorageError("storage.legacy_queue_mapping_mismatch")
        conn.execute("SET LOCAL search_path TO agentos,pg_catalog")
        if not conn.execute("SELECT pg_has_role(current_user,nspowner,'MEMBER') FROM pg_namespace WHERE nspname='agentos'").fetchone()[0]:
            raise StorageError("storage.legacy_queue_admin_required")
        conn.execute("SELECT set_config('agentos.workspace_id',%s,true),set_config('agentos.principal_id',%s,true)",
                     (str(scope.workspace), str(scope.principal)))
        with conn.cursor(row_factory=dict_row) as runtime:
            runtime.execute("SELECT agentos.require_access(NULL,false)")
            for project in set(mission_projects.values()):
                require_project(runtime, scope, project, write=True)
            if runtime.execute("SELECT position FROM journal_heads WHERE workspace_id=%s FOR UPDATE", (scope.workspace,)).fetchone() is None:
                raise StorageError("storage.workspace_unavailable")
            if (runtime.execute("SELECT 1 FROM queue_entries WHERE workspace_id=%s LIMIT 1", (scope.workspace,)).fetchone()
                    or runtime.execute("SELECT 1 FROM journal WHERE workspace_id=%s AND stream LIKE 'queue:%%' LIMIT 1", (scope.workspace,)).fetchone()):
                raise StorageError("storage.legacy_queue_target_not_empty")
            archives = []
            for row in rows:
                current = normalized(row)
                mission, project = row["mission_id"], mission_projects[row["mission_id"]]
                original = source.execute("SELECT digest FROM nodes WHERE id=? AND type='Mission'", (mission,)).fetchone()
                target = runtime.execute("SELECT g.digest FROM graph_nodes g JOIN missions m "
                                         "ON m.workspace_id=g.workspace_id AND m.project_id=g.project_id AND m.id=g.id "
                                         "WHERE g.workspace_id=%s AND g.project_id=%s AND g.id=%s AND g.type='Mission'",
                                         (scope.workspace, project, mission)).fetchone()
                if original is None or target is None or original["digest"] != target["digest"]:
                    raise StorageError("storage.legacy_queue_mission_mismatch")
                archive = blobs.put_json({"schema": "agentos.legacy-queue-row.v1", "row": row,
                                          "mission_digest": original["digest"], "project": str(project)})
                body = {"schema": "agentos.queue-history.v1", "kind": "queue.baseline", "mission": mission,
                        "prior": None, "current": current, "legacy_ref": archive,
                        "legacy_history_covered": mission not in uncovered}
                position = append(runtime, scope, project, stream=f"queue:{mission}", version=0,
                                  kind="queue.baseline", payload=body)
                runtime.execute("INSERT INTO queue_entries VALUES(%s,%s,%s,%s,%s,0,%s)",
                                (scope.workspace, project, mission, current["entered_at"], row["interval"], position))
                archives.append(archive)
        if not comparison(conn, scope.workspace)["equal"]:
            raise StorageError("storage.legacy_queue_comparison_failed")
        verify_artifacts(conn, scope.workspace, blobs)
        return {"rows": len(rows), "source_archives": archives,
                "uncovered_legacy_rows": coverage["uncovered_legacy_rows"],
                "service_ready": False, "work_launched": False}


def verify_artifacts(conn, workspace, blobs):
    """Recovery must retain exact legacy rows even after later queue transitions."""
    verified = 0
    for envelope in envelopes(conn, workspace, "queue.baseline"):
        body = envelope["payload"]
        if "legacy_ref" not in body:
            continue
        archive = blobs.read_json(body["legacy_ref"])
        if (archive["schema"] != "agentos.legacy-queue-row.v1" or archive["project"] != envelope["project"]
                or normalized(archive["row"]) != body["current"]):
            raise StorageError("storage.legacy_queue_archive_mismatch")
        verified += 1
    return verified
