"""Hash-bound private credential versions and cold comparison of live authority."""

from agentos.principals import Principal
from .credential_history import digest, bound_principal
from .database import StorageError
from .journal import _append, envelopes


def principal(metadata):
    return Principal(**{key: value for key, value in metadata.items() if key not in {"epoch", "fenced"}})


def current(cursor, workspace, identity):
    return cursor.execute("SELECT * FROM bearer_credentials WHERE workspace_id=%s AND principal_id=%s",
        (workspace, identity)).fetchone()


def record(cursor, workspace, identity, prior, token_hash, metadata, operation):
    from psycopg.types.json import Jsonb
    version = prior["version"] + 1 if prior else 0
    if prior:
        saved = cursor.execute("SELECT h.archive,h.source_position,convert_from(j.body,'UTF8')::jsonb #>> '{payload,digest}' AS digest "
            "FROM bearer_history h JOIN journal j ON j.workspace_id=h.workspace_id AND j.position=h.source_position "
            "WHERE h.workspace_id=%s AND h.principal_id=%s AND h.version=%s AND j.kind='credential.bearer'",
            (workspace, identity, prior["version"])).fetchone()
        if (saved is None or saved["source_position"] != prior["source_position"]
                or saved["digest"] != digest(saved["archive"])
                or any(saved["archive"][k] != prior[k] for k in ("token_hash", "metadata", "version"))):
            raise StorageError("storage.bearer_unrecorded_drift")
    archive = {"workspace": str(workspace), "principal": str(identity), "version": version,
        "token_hash": token_hash, "metadata": metadata, "operation": operation,
        "actor": cursor.execute("SELECT session_user AS actor").fetchone()["actor"]}
    position = _append(cursor, workspace, None, None, stream=f"bearer:{identity}", version=version,
        kind="credential.bearer", payload={"digest": digest(archive)})
    cursor.execute("INSERT INTO bearer_history VALUES(%s,%s,%s,%s,%s)",
        (workspace, identity, version, Jsonb(archive), position))
    cursor.execute("INSERT INTO bearer_credentials VALUES(%s,%s,%s,%s,%s,%s) "
        "ON CONFLICT(workspace_id,principal_id) DO UPDATE SET token_hash=EXCLUDED.token_hash,version=EXCLUDED.version,"
        "metadata=EXCLUDED.metadata,source_position=EXCLUDED.source_position",
        (workspace, identity, token_hash, version, Jsonb(metadata), position))
    return principal(metadata)


def verify(conn, workspace):
    from psycopg.rows import dict_row
    with conn.cursor(row_factory=dict_row) as cursor:
        histories = {row["source_position"]: row for row in cursor.execute(
            "SELECT * FROM agentos.bearer_history WHERE workspace_id=%s", (workspace,))}
        actual = {str(row["principal_id"]): row for row in cursor.execute(
            "SELECT * FROM agentos.bearer_credentials WHERE workspace_id=%s", (workspace,))}
    latest, seen = {}, set()
    for fact in envelopes(conn, workspace, "credential.bearer"):
        stored = histories.get(fact["position"])
        if stored is None:
            raise StorageError("storage.bearer_history_mismatch")
        body = stored["archive"]
        identity = str(stored["principal_id"])
        prior = latest.get(identity)
        if (fact["payload"] != {"digest": digest(body)} or fact["project"] is not None
                or body["workspace"] != str(workspace) or body["principal"] != identity
                or body["version"] != (prior["version"] + 1 if prior else 0)
                or body["version"] != stored["version"] or fact["version"] != stored["version"]
                or fact["stream"] != f"bearer:{identity}"):
            raise StorageError("storage.bearer_history_mismatch")
        latest[identity] = {**body, "source_position": stored["source_position"]}
        bound_principal(conn, workspace, body["metadata"]["principal_id"], identity)
        seen.add(stored["source_position"])
    if set(histories) != seen or set(actual) != set(latest) or any(
            any(row[key] != latest[identity][key] for key in ("version", "token_hash", "metadata", "source_position"))
            for identity, row in actual.items()):
        raise StorageError("storage.bearer_projection_mismatch")
    return {"equal": True, "credentials": len(actual), "versions": len(histories)}
