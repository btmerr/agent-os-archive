"""Import durable conversation navigation without adopting or approving work."""

import json

from agentos import conversation_history as history
from agentos.postgres_import import _private_snapshot
from .conversations import _root, comparison
from .database import StorageError, require_project
from .graph import verify as verify_graph
from .journal import append, envelopes
from .workflow_source import graph_manifest, timestamp


def normalized(row):
    if (set(row) != {"conversation_root", "mission_id", "updated_at"}
            or not isinstance(row["conversation_root"], str) or not row["conversation_root"]
            or row["mission_id"] is not None and (not isinstance(row["mission_id"], str) or not row["mission_id"])
            or not isinstance(row["updated_at"], str)):
        raise StorageError("storage.legacy_conversation_row_invalid")
    return {**row, "updated_at": timestamp(row["updated_at"])}


def _binding(source, row, event, project, manifest):
    root, mission = row["conversation_root"], row["mission_id"]
    revision = event["payload"]["revision_id"] if event else None
    if history.root(source, root) != root or revision is not None and history.root(source, revision) != root:
        raise StorageError("storage.legacy_conversation_root_mismatch")
    links = [root, mission, revision, event["id"] if event else None]
    if any(manifest["node_projects"].get(link) != str(project) for link in links if link is not None):
        raise StorageError("storage.legacy_conversation_scope_mismatch")
    if event:
        causal = source.execute("SELECT id FROM edges WHERE src=? AND dst=? AND type='produced' AND kind='asserted'",
                                (revision or root, event["id"])).fetchall()
        if not any(manifest["edge_projects"].get(str(edge["id"])) == str(project) for edge in causal):
            raise StorageError("storage.legacy_conversation_causal_link_missing")
    if mission is not None:
        candidates = source.execute("SELECT e.id,e.src FROM edges e JOIN nodes n ON n.id=e.src "
            "JOIN nodes m ON m.id=e.dst WHERE e.dst=? AND e.type='proposes' AND e.kind='asserted' "
            "AND n.type='Conversation' AND m.type='Mission' ORDER BY e.id LIMIT 10001", (mission,)).fetchall()
        if len(candidates) > 10000:
            raise StorageError("storage.legacy_conversation_proposal_limit")
        matching = [edge for edge in candidates if (edge["src"] == revision if revision is not None
                    else history.root(source, edge["src"]) == root)]
        if not matching:
            raise StorageError("storage.legacy_conversation_proposal_missing")
        if not any(manifest["node_projects"].get(edge["src"]) == str(project)
                   and manifest["edge_projects"].get(str(edge["id"])) == str(project) for edge in matching):
            raise StorageError("storage.legacy_conversation_scope_mismatch")
    return revision


def import_conversations(conn, snapshot, scope, *, conversation_projects, blobs):
    """Admin-only atomic adoption after same-snapshot graph import.

    A recorded revision survives. A legacy association without revision facts
    stays unknown even when newer graph revisions or proposal edges exist.
    """
    from psycopg.rows import dict_row

    with _private_snapshot(snapshot) as graph, conn.transaction():
        if not graph.verify_integrity()["healthy"]:
            raise StorageError("storage.legacy_conversation_graph_unhealthy")
        source = graph.operational()
        if {row["name"] for row in source.execute("PRAGMA table_info(conversations)")} != {"conversation_root", "mission_id", "updated_at"}:
            raise StorageError("storage.legacy_conversation_schema_mismatch")
        coverage = history.comparison(source)
        if coverage["mismatched_rows"]:
            raise StorageError("storage.legacy_conversation_history_mismatch")
        rows = [dict(row) for row in source.execute("SELECT * FROM conversations ORDER BY conversation_root")]
        if set(conversation_projects) != {row["conversation_root"] for row in rows}:
            raise StorageError("storage.legacy_conversation_mapping_mismatch")
        latest = {}
        for row in source.execute("SELECT id,payload,digest FROM nodes WHERE type='Event' "
                                  "AND json_extract(payload,'$.kind') IN (?,?) ORDER BY rowid", history.KINDS):
            event = {**dict(row), "payload": json.loads(row["payload"])}
            latest[event["payload"]["current"]["conversation_root"]] = event
        conn.execute("SET LOCAL search_path TO agentos,pg_catalog")
        if not conn.execute("SELECT pg_has_role(current_user,nspowner,'MEMBER') FROM pg_namespace WHERE nspname='agentos'").fetchone()[0]:
            raise StorageError("storage.legacy_conversation_admin_required")
        conn.execute("SELECT set_config('agentos.workspace_id',%s,true),set_config('agentos.principal_id',%s,true)",
                     (str(scope.workspace), str(scope.principal)))
        with conn.cursor(row_factory=dict_row) as runtime:
            runtime.execute("SELECT agentos.require_access(NULL,false)")
            for project in set(conversation_projects.values()):
                require_project(runtime, scope, project, write=True)
            if runtime.execute("SELECT position FROM journal_heads WHERE workspace_id=%s FOR UPDATE", (scope.workspace,)).fetchone() is None:
                raise StorageError("storage.workspace_unavailable")
            if (runtime.execute("SELECT 1 FROM conversation_bindings WHERE workspace_id=%s LIMIT 1", (scope.workspace,)).fetchone()
                    or runtime.execute("SELECT 1 FROM journal WHERE workspace_id=%s AND stream LIKE 'conversation:%%' LIMIT 1", (scope.workspace,)).fetchone()):
                raise StorageError("storage.legacy_conversation_target_not_empty")
            manifest = graph_manifest(conn, source, scope.workspace, blobs)
            if not verify_graph(conn, scope.workspace)["healthy"]:
                raise StorageError("storage.legacy_conversation_graph_unhealthy")
            archives, unknown = [], []
            for row in rows:
                current = normalized(row)
                root, project = row["conversation_root"], conversation_projects[row["conversation_root"]]
                event = latest.get(root)
                revision = _binding(source, row, event, project, manifest)
                if _root(runtime, scope, project, revision or root) != root:
                    raise StorageError("storage.legacy_conversation_root_mismatch")
                archive = blobs.put_json({"schema": "agentos.legacy-conversation-row.v1", "project": str(project),
                                          "row": row, "history_event": event})
                body = {"schema": "agentos.conversation-history.v1", "kind": "conversation.baseline",
                        "prior": None, "current": current, "revision_id": None, "legacy_revision_id": revision,
                        "legacy_ref": archive, "legacy_history_covered": event is not None}
                position = append(runtime, scope, project, stream=f"conversation:{root}", version=0,
                                  kind="conversation.baseline", payload=body)
                runtime.execute("INSERT INTO conversation_bindings VALUES(%s,%s,%s,%s,%s,%s,0,%s)",
                                (scope.workspace, project, root, revision, row["mission_id"], current["updated_at"], position))
                archives.append(archive)
                if revision is None:
                    unknown.append(root)
        if not comparison(conn, scope.workspace)["equal"]:
            raise StorageError("storage.legacy_conversation_comparison_failed")
        verify_artifacts(conn, scope.workspace, blobs)
        return {"rows": len(rows), "source_archives": archives, "unknown_revision_roots": unknown,
                "uncovered_legacy_rows": coverage["uncovered_rows"], "service_ready": False, "work_launched": False}


def verify_artifacts(conn, workspace, blobs):
    """Retain exact legacy navigation evidence after later native bindings."""
    verified = 0
    for envelope in envelopes(conn, workspace, "conversation.baseline"):
        body = envelope["payload"]
        if "legacy_ref" not in body:
            continue
        archive = blobs.read_json(body["legacy_ref"])
        event = archive["history_event"]
        revision = event["payload"]["revision_id"] if event else None
        if (archive["schema"] != "agentos.legacy-conversation-row.v1" or archive["project"] != envelope["project"]
                or normalized(archive["row"]) != body["current"] or revision != body["legacy_revision_id"]
                or (event is not None) != body["legacy_history_covered"]
                or event is not None and event["payload"]["current"] != archive["row"]):
            raise StorageError("storage.legacy_conversation_archive_mismatch")
        verified += 1
    return verified
