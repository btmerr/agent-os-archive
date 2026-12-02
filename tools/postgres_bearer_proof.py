"""Disposable native bearer authority, HTTP authentication and private restore."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import json
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentos.principals import PrincipalError, _token_hash
from agentos.storage import bearer_history, recovery
from agentos.storage.bearer import CredentialAdmin, PostgresPrincipalStore
from agentos.storage.blobs import BlobStore
from agentos.storage.database import Database, StorageError
from agentos.storage.identity import IdentityAdmin
from tools.postgres_bearer_http_checks import http_checks
from tools.postgres_core_proof import rejected
from tools.postgres_rehearsal import native_fixture, proof_cli, scoped_identity, restored_native_fixture


def denied(code, callback):
    try:
        callback()
    except PrincipalError as exc:
        assert exc.code == code, (exc.code, code)
    else:
        raise AssertionError("credential rejection required")


def history(conn, workspace):
    with conn.transaction():
        return bearer_history.verify(conn, workspace)


def checks(admin, database, scope, mapping):
    import psycopg
    issuer = CredentialAdmin(admin, scope.workspace)
    resolver = PostgresPrincipalStore(database, scope.workspace)
    assert not resolver.configured()
    denied("unauthorized", lambda: resolver.resolve("unknown"))
    rejected(StorageError, lambda: issuer.enroll("unmapped", "fixture unmapped token"))
    credentials = {}
    for subject in mapping:
        _principal, credentials[subject] = issuer.create(subject, scope="read-only" if subject == "reader" else "full",
            expires_at="2000-01-01T00:00:00Z" if subject == "expired" else None)
    assert resolver.configured()
    assert resolver.resolve(credentials["owner"]).principal_id == "owner"
    assert not resolver.resolve(credentials["owner"]).owner
    issuer.set_owner("owner", True)
    assert resolver.resolve(credentials["owner"]).owner
    denied("insufficient_scope", lambda: resolver.resolve(credentials["reader"], required_scope="full"))
    denied("credential_expired", lambda: resolver.resolve(credentials["expired"]))
    issuer.revoke("revoked")
    denied("credential_revoked", lambda: resolver.resolve(credentials["revoked"]))
    denied("principal_revoked", lambda: issuer.rotate("revoked"))
    with database.transaction(scope) as conn:
        def statement(sql):
            with conn.transaction():
                conn.execute(sql)
        for table in ("bearer_credentials", "bearer_history"):
            rejected(psycopg.errors.InsufficientPrivilege, lambda: statement("SELECT * FROM " + table))
            rejected(psycopg.errors.InsufficientPrivilege, lambda: statement("DELETE FROM " + table))
        assert conn.execute("SELECT count(*) AS n FROM journal WHERE kind='credential.bearer'").fetchone()["n"] == 0
        rejected(StorageError, lambda: CredentialAdmin(conn, scope.workspace).set_owner("reader", True))
        from agentos.storage.journal import _append
        def forged_fact():
            with conn.transaction():
                _append(conn, scope.workspace, None, None, stream="bearer:forged", version=0,
                    kind="credential.bearer", payload={"digest": "fixture"})
        rejected(psycopg.errors.InsufficientPrivilege, forged_fact)
    def malformed(update):
        from psycopg.types.json import Jsonb
        with admin.transaction():
            admin.execute("UPDATE agentos.bearer_credentials SET metadata=metadata || %s WHERE workspace_id=%s "
                "AND principal_id=%s", (Jsonb(update), scope.workspace, mapping["reader"]))
    for update in ({"scope": None}, {"owner": "true"}, {"fenced": None}, {"epoch": -1}):
        rejected(psycopg.errors.CheckViolation, lambda: malformed(update))
    with patch("agentos.storage.bearer_history._append", side_effect=RuntimeError("fixture journal rollback")):
        rejected(RuntimeError, lambda: issuer.rotate("owner", token="fixture failed replacement"))
    assert resolver.resolve(credentials["owner"]).owner
    denied("unauthorized", lambda: resolver.resolve("fixture failed replacement"))
    other = IdentityAdmin(admin).workspace("other bearer tenant")
    other_resolver = PostgresPrincipalStore(database, other)
    denied("unauthorized", lambda: other_resolver.resolve(credentials["owner"]))
    assert not other_resolver.configured()
    # The real catalog's revocation is independent of credential metadata.
    IdentityAdmin(admin).revoke(scope.workspace, mapping["catalog-revoked"])
    denied("credential_revoked", lambda: resolver.resolve(credentials["catalog-revoked"]))
    denied("principal_revoked", lambda: issuer.rotate("catalog-revoked"))
    assert history(admin, scope.workspace)["equal"]
    with admin.transaction():
        admin.execute("UPDATE agentos.bearer_credentials SET metadata=jsonb_set(metadata,'{owner}','true') "
            "WHERE workspace_id=%s AND principal_id=%s", (scope.workspace, mapping["reader"]))
        rejected(StorageError, lambda: bearer_history.verify(admin, scope.workspace))
        rejected(StorageError, lambda: issuer.rotate("reader"))
        raise psycopg.Rollback()
    with admin.transaction():
        admin.execute("DELETE FROM agentos.bearer_history WHERE workspace_id=%s AND version=0", (scope.workspace,))
        rejected(StorageError, lambda: bearer_history.verify(admin, scope.workspace))
        raise psycopg.Rollback()
    raw = b"".join(bytes(row[0]) for row in admin.execute("SELECT body FROM agentos.journal WHERE workspace_id=%s", (scope.workspace,)))
    for token in credentials.values():
        assert token.encode() not in raw and _token_hash(token).encode() not in raw
    archived = json.dumps(admin.execute("SELECT jsonb_agg(archive) FROM agentos.bearer_history WHERE workspace_id=%s", (scope.workspace,)).fetchone()[0])
    assert all(token not in archived for token in credentials.values())
    return credentials


def race(dsn, workspace, subject, token):
    import psycopg
    with psycopg.connect(dsn, autocommit=True) as conn:
        issuer = CredentialAdmin(conn, workspace)
        try:
            return issuer.enroll(subject, token).principal_id
        except PrincipalError as exc:
            assert exc.code == "principal_exists"
            return None


def prove(binaries):
    from psycopg.conninfo import make_conninfo
    with TemporaryDirectory(prefix="aos-bearer-") as directory, native_fixture(binaries) as (dsn, admin):
        root = Path(directory)
        scope, _reader, project, _ = scoped_identity(admin, "native bearers")
        catalog = IdentityAdmin(admin)
        person = catalog.person(scope.workspace, "credential subjects")
        mapping = {subject: catalog.principal(scope.workspace, person, provider="legacy-agent-api", subject=subject)
            for subject in ("owner", "reader", "expired", "revoked", "catalog-revoked")}
        database = Database(make_conninfo(dsn, user="aos_runtime"), max_connections=4)
        try:
            credentials = checks(admin, database, scope, mapping)
            catalog.principal(scope.workspace, person, provider="legacy-agent-api", subject="racing")
            with ThreadPoolExecutor(max_workers=4) as workers:
                winners = list(workers.map(lambda i: race(dsn, scope.workspace, "racing", f"fixture racing token {i}"), range(4)))
            assert winners.count("racing") == 1
            admin.execute("CREATE ROLE aos_bearer_outside NOLOGIN NOSUPERUSER NOBYPASSRLS")
            assert admin.execute("SELECT has_function_privilege('aos_bearer_outside',"
                "'agentos.resolve_bearer(uuid,text,text)','EXECUTE')").fetchone()[0] is False
            http_checks(database, admin)
            with restored_native_fixture(binaries, admin, scope.workspace, root, BlobStore(root / "bodies"), []) as (restored, _):
                restored_db = Database(make_conninfo(restored.info.dsn, user="aos_runtime"))
                try:
                    issuer = CredentialAdmin(restored, scope.workspace)
                    resolver = PostgresPrincipalStore(restored_db, scope.workspace)
                    before = history(restored, scope.workspace)
                    with patch("agentos.storage.bearer_history._append", side_effect=RuntimeError("fixture fence rollback")):
                        rejected(RuntimeError, issuer.fence)
                    assert history(restored, scope.workspace) == before
                    assert issuer.fence()["fenced_credentials"] == 6
                    denied("credential_reconciliation_required", lambda: resolver.resolve(credentials["owner"]))
                    issuer.set_owner("owner", False)
                    denied("credential_reconciliation_required", lambda: resolver.resolve(credentials["owner"]))
                    _, new_token = issuer.rotate("owner")
                    assert resolver.resolve(new_token).principal_id == "owner"
                    denied("unauthorized", lambda: resolver.resolve(credentials["owner"]))
                    assert recovery.verify(restored, scope.workspace, BlobStore(root / "bodies"))["healthy"]
                finally:
                    restored_db.close()
            return {"native_bearer_resolution_and_http_replay": True, "explicit_identity_only": True,
                "runtime_cannot_read_or_change_credentials": True, "private_version_history_and_rollback": True,
                "concurrent_enrollment_one_winner": True, "expiry_rotation_revocation_and_scope_denials": True,
                "cold_restore_fenced_until_explicit_rotation": True,
                "legacy_credentials_activated": False, "providers_invoked": False, "production_connected": False}
        finally:
            database.close()


if __name__ == "__main__":
    proof_cli(prove, __doc__)
