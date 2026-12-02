"""Content-bound command results committed with their domain mutation."""

import hashlib

from agentos.ids import canonical_json
from .database import StorageError, require_project


def execute(database, scope, project, operation, key, payload, mutate):
    from psycopg.types.json import Jsonb

    if not isinstance(key, str) or not 1 <= len(key) <= 256:
        raise ValueError("storage.invalid_idempotency_key")
    digest = hashlib.sha256(canonical_json(payload).encode()).hexdigest()
    with database.transaction(scope) as conn:
        require_project(conn, scope, project, write=True)
        inserted = conn.execute(
            "INSERT INTO commands(workspace_id,principal_id,operation,key,project_id,digest) "
            "VALUES(%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING RETURNING key",
            (scope.workspace, scope.principal, operation, key, project, digest)).fetchone()
        if inserted is None:
            previous = conn.execute(
                "SELECT project_id,digest,result FROM commands WHERE workspace_id=%s AND principal_id=%s "
                "AND operation=%s AND key=%s", (scope.workspace, scope.principal, operation, key)).fetchone()
            if previous is None or previous["digest"] != digest or str(previous["project_id"]) != str(project):
                raise StorageError("storage.idempotency_conflict")
            if previous["result"] is None:
                raise StorageError("storage.command_ambiguous")
            return previous["result"]
        result = mutate(conn)
        if result is None:
            raise StorageError("storage.command_result_required")
        conn.execute("UPDATE commands SET result=%s WHERE workspace_id=%s AND principal_id=%s "
                     "AND operation=%s AND key=%s", (Jsonb(result), scope.workspace,
                                                   scope.principal, operation, key))
        return result
