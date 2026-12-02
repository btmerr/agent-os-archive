#!/usr/bin/env python3
"""Prove native HTTP replay and exact legacy-ledger import on private fixtures."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import functools
import json
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agentos.idempotency import RequestIdempotency
from agentos.storage.database import Database, Scope, StorageError
from agentos.storage.identity import IdentityAdmin
from agentos.storage.replay import RequestReplay
from agentos.storage.replay_import import import_replay, verify
from tools.postgres_core_proof import rejected
from tools.postgres_rehearsal import native_fixture


def source_fixture(path):
    source = RequestIdempotency(path)
    source.begin("automation", "completed", "/fixture", "digest")
    source.complete("automation", "completed", "/fixture", "digest", 201, '{ "exact": "café" }')
    source.begin("legacy-agent", "uncertain", "/fixture", "digest")
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("INSERT INTO agent_api_idempotency VALUES('old-key','/fixture','digest','completed','old',200,'{\"private\":true}',1,2)")
        conn.commit()


def http_proof(store):
    from agentos.server import make_handler
    from tests.test_principals import AgentPrincipalAPITest

    # Exercise the actual auth/body/handler/replay pipeline, with mutations
    # mocked by the existing disposable principal fixture. No agent is run.
    with patch("tests.test_principals.make_handler", functools.partial(make_handler, request_replay=store)):
        suite = unittest.TestSuite([AgentPrincipalAPITest("test_http_replay_uses_authenticated_principal_not_body_actor")])
        result = unittest.TextTestRunner().run(suite)
    assert result.wasSuccessful()


def prove(binaries):
    import psycopg
    from psycopg.conninfo import make_conninfo

    with TemporaryDirectory(prefix="aos-replay-proof-") as root, native_fixture(binaries) as (dsn, admin):
        identity = IdentityAdmin(admin)
        workspace = identity.workspace("replay")
        person = identity.person(workspace, "fixture")
        mapping = {name: identity.principal(workspace, person, provider="legacy-agent-api", subject=name)
                   for name in ("automation", "legacy-agent")}
        path = Path(root) / "closed.sqlite3"
        source_fixture(path)
        rejected(StorageError, lambda: import_replay(admin, workspace, path, {}))
        rejected(StorageError, lambda: import_replay(admin, workspace, path, dict.fromkeys(mapping, mapping["automation"])))
        rejected(StorageError, lambda: import_replay(admin, workspace, path, {
            "automation": mapping["legacy-agent"], "legacy-agent": mapping["automation"]}))
        with patch("agentos.storage.replay_import.verify", return_value={"healthy": False}):
            rejected(StorageError, lambda: import_replay(admin, workspace, path, mapping))
        assert admin.execute("SELECT count(*) FROM agentos.replay_import_rows").fetchone()[0] == 0
        imported = import_replay(admin, workspace, path, mapping)
        assert imported["healthy"] and imported["imported_rows"] == 3
        rejected(StorageError, lambda: import_replay(admin, workspace, path, mapping))
        runtime = Database(make_conninfo(dsn, user="aos_runtime"), max_connections=4)
        resolve = lambda actor: runtime.resolve_verified_identity(workspace, provider="legacy-agent-api", subject=actor)
        store = RequestReplay(runtime, resolve)
        try:
            rejected(StorageError, lambda: store.begin("unknown", "key", "/fixture", "digest"))
            completed = store.begin("automation", "completed", "/fixture", "digest")
            assert (completed.action, completed.status, completed.response_json) == ("replay", 201, '{ "exact": "café" }')
            assert store.begin("automation", "completed", "/other", "digest").action == "conflict"
            assert store.begin("legacy-agent", "uncertain", "/fixture", "digest").action == "ambiguous"
            for actor in mapping:
                response = store.begin(actor, "old-key", "/fixture", "digest")
                assert response.action == "ambiguous" and response.response_json is None
            assert store.begin("automation", "owned", "/fixture", "digest").action == "execute"
            rejected(RuntimeError, lambda: store.complete("legacy-agent", "owned", "/fixture", "digest", 200, "{}"))
            other_process = RequestReplay(runtime, resolve)
            assert other_process.begin("automation", "owned", "/fixture", "digest").action == "ambiguous"
            rejected(RuntimeError, lambda: other_process.complete("automation", "owned", "/fixture", "digest", 200, "{}"))
            waiting = threading.Event()
            original_wait = store._condition.wait
            def wait(timeout):
                waiting.set()
                return original_wait(timeout)
            with patch.object(store._condition, "wait", side_effect=wait), ThreadPoolExecutor(max_workers=1) as pool:
                follower = pool.submit(store.begin, "automation", "owned", "/fixture", "digest", follower_timeout=2)
                assert waiting.wait(2)
                store.complete("automation", "owned", "/fixture", "digest", 202, "{\"ok\":true}")
                assert follower.result(3).action == "replay"
            # Independent server-instance identities contend on pooled connections.
            contenders = [RequestReplay(runtime, resolve) for _ in range(8)]
            barrier = threading.Barrier(len(contenders))
            def contend(candidate):
                barrier.wait(timeout=3)
                return candidate.begin("automation", "race", "/fixture", "digest").action
            with ThreadPoolExecutor(max_workers=8) as pool:
                outcomes = list(pool.map(contend, contenders))
            assert outcomes.count("execute") == 1 and outcomes.count("ambiguous") == 7
            http_proof(store)
            with runtime.transaction(resolve("legacy-agent")) as conn:
                assert conn.execute("SELECT count(*) AS n FROM request_replay WHERE principal_id=%s", (mapping["automation"],)).fetchone()["n"] == 0
                rejected(psycopg.errors.InsufficientPrivilege, lambda: conn.execute("SELECT * FROM replay_import_rows"))
            with runtime.transaction(resolve("automation")) as conn:
                rejected(psycopg.errors.InsufficientPrivilege, lambda: conn.execute("DELETE FROM request_replay"))
            other_workspace = identity.workspace("independent tenant")
            other_person = identity.person(other_workspace, "different person")
            identity.principal(other_workspace, other_person, provider="legacy-agent-api", subject="automation")
            other_resolve = lambda actor: runtime.resolve_verified_identity(other_workspace, provider="legacy-agent-api", subject=actor)
            other_tenant = RequestReplay(runtime, other_resolve)
            assert other_tenant.begin("automation", "completed", "/fixture", "digest").action == "execute"
            with runtime.transaction(other_resolve("automation")) as conn:
                assert conn.execute("SELECT count(*) AS n FROM request_replay").fetchone()["n"] == 1
                rejected(psycopg.errors.InsufficientPrivilege, lambda: conn.execute(
                    "INSERT INTO request_replay(workspace_id,principal_id,key,route,request_digest,state,owner_instance,created_at,updated_at) "
                    "VALUES(%s,%s,'forged','/fixture','digest','pending','forged',0,0)", (workspace, mapping["automation"])))
            with admin.transaction():
                assert verify(admin, workspace)["healthy"]
                admin.execute("UPDATE agentos.request_replay SET response_json='tampered' WHERE key='completed'")
                assert not verify(admin, workspace)["healthy"]
                raise psycopg.Rollback()
            identity.revoke(workspace, mapping["automation"])
            rejected(StorageError, lambda: store.begin("automation", "completed", "/fixture", "digest"))
            # A reused physical connection cannot retain the previous scope.
            with runtime.transaction(Scope(workspace, mapping["legacy-agent"])) as conn:
                assert conn.execute("SELECT count(*) AS n FROM request_replay WHERE principal_id=%s", (mapping["automation"],)).fetchone()["n"] == 0
        finally:
            runtime.close()
        return {"schema": "agentos.request-replay-proof.v1", "exact_legacy_rows_retained": imported,
                "unknown_owners_never_disclosed_or_executed": True, "identity_and_process_fencing": True,
                "eight_instance_race_one_reservation": True, "http_authenticated_replay": True,
                "failed_import_rolled_back": True, "production_connected": False}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--postgres-bin", type=Path, required=True)
    print(json.dumps(prove(parser.parse_args().postgres_bin), indent=2))
