"""Adopt a closed policy staging snapshot as evidence, never as active policy."""

from pathlib import PurePosixPath

from agentos.postgres_import import _private_snapshot
from .database import StorageError, require_project
from .journal import append
from .graph import verify as verify_graph
from .policy_staging import event_reader, verify
from .policy_staging_source import markers, files, records
from .workflow_source import graph_manifest


def import_staging(conn, snapshot, scope, *, stage_root, legacy_stage_root, policy_path, projects, anchor_project, blobs):
    from psycopg.rows import dict_row
    from psycopg.types.json import Jsonb

    if any(not isinstance(path, str) or not PurePosixPath(path).is_absolute() for path in (policy_path, legacy_stage_root)):
        raise ValueError("storage.policy_staging_path_required")
    if PurePosixPath(legacy_stage_root) != PurePosixPath(policy_path).parent:
        raise ValueError("storage.policy_staging_directory_binding_mismatch")
    projects = dict(projects)
    with conn.transaction(), _private_snapshot(snapshot) as frozen:
        owner = conn.execute("SELECT pg_has_role(current_user,nspowner,'MEMBER') FROM pg_namespace WHERE nspname='agentos'").fetchone()[0]
        if not owner:
            raise StorageError("storage.policy_staging_admin_required")
        conn.execute("SET LOCAL search_path TO agentos,pg_catalog")
        conn.execute("SELECT set_config('agentos.workspace_id',%s,true),set_config('agentos.principal_id',%s,true)",
                     (str(scope.workspace), str(scope.principal)))
        with conn.cursor(row_factory=dict_row) as writer:
            for project in {anchor_project, *projects.values()}:
                require_project(writer, scope, project, write=True)
            if writer.execute("SELECT 1 FROM journal WHERE workspace_id=%s AND kind LIKE 'policy_staging.%%' LIMIT 1", (scope.workspace,)).fetchone():
                raise StorageError("storage.policy_staging_target_not_empty")
            source = frozen.operational()
            if not frozen.verify_integrity()["healthy"]:
                raise StorageError("storage.policy_staging_graph_unhealthy")
            baseline = graph_manifest(conn, source, scope.workspace, blobs)
            if not verify_graph(conn, scope.workspace)["healthy"]:
                raise StorageError("storage.policy_staging_graph_unhealthy")
            captured = files(stage_root)
            manifest = {"schema": "agentos.legacy-policy-staging.v1", "policy_path": policy_path, "legacy_stage_root": legacy_stage_root,
                        "markers": markers(source), "files": {name: blobs.put(body) for name, body in captured.items()},
                        "projects": {key: str(value) for key, value in projects.items()}, "events": {}}
            native_event = event_reader(conn, scope.workspace)
            def captured_event(identity):
                if identity not in manifest["events"]:
                    node = frozen.get(identity)
                    event = {"type": node.type, "payload": dict(node.payload), "project": baseline["node_projects"][identity]} if node else None
                    if event is not None and native_event(identity) != event:
                        raise StorageError("storage.policy_staging_event_changed")
                    manifest["events"][identity] = event
                return manifest["events"][identity]
            entries = list(records(manifest, blobs, captured_event))
            if set(projects) != {record["source_key"] for record, _ in entries}:
                raise StorageError("storage.policy_staging_mapping_mismatch")
            reference = blobs.put_json(manifest)
            for record, event in entries:
                key = record["source_key"]
                project = projects[key]
                if event and event["project"] != str(project):
                    raise StorageError("storage.policy_staging_project_mismatch")
                position = append(writer, scope, project, stream="policy_staging:" + key, version=0,
                                  kind="policy_staging.baseline", payload=record)
                writer.execute("INSERT INTO policy_staging(workspace_id,project_id,source_key,event_id,graph_event_id,body,status,source_position) "
                    "VALUES(%s,%s,%s,%s,%s,%s,'reconciliation_required',%s)",
                    (scope.workspace, project, key, record["event_id"], record["graph_event_id"], Jsonb(record), position))
            append(writer, scope, anchor_project, stream="legacy:policy_staging", version=0, kind="policy_staging.imported",
                   payload={"manifest_ref": reference, "entries": len(entries), "policy_activated": False})
        if files(stage_root) != captured:
            raise StorageError("storage.policy_staging_source_changed")
        result = verify(conn, scope.workspace, blobs)
        if not result["equal"]:
            raise StorageError("storage.policy_staging_comparison_failed")
        return {**result, "manifest_ref": reference, "source_rows": len(manifest["markers"]),
                "stage_files": len(captured), "policy_activated": False, "service_ready": False}
