"""Disposable preservation of device and capability authority without activation."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import hashlib
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentos import connector_devices, push
from agentos.graph import Graph
from agentos.storage import credential_import, recovery, security_import
from agentos.storage.blobs import BlobStore
from agentos.storage.database import StorageError
from agentos.storage.legacy import import_graph
from agentos.storage.security_history import verify
from agentos.storage.security_source import FIELDS, rows, validate
from tools.postgres_core_proof import rejected
from tools.postgres_credential_proof import private_storage, denied_import_roles, denied_runtime_history
from tools.postgres_host_fixture import closed_graph, legacy_tables
from tools.postgres_rehearsal import native_fixture, scoped_identity, restored_native_fixture, proof_cli

# Optional extras this proof needs; the release runner reports a missing
# one as unavailable runtime, not as a product failure.
REQUIRED_EXTRAS = (("duckdb", "analytics"),)

# The retired operational SQLite capability table. A legacy state root still
# carries rows in this shape, and the PostgreSQL import reads them.
LEGACY_CAPABILITY_DDL = """
CREATE TABLE IF NOT EXISTS notification_action_capabilities (
  nonce_digest TEXT PRIMARY KEY,
  decision_id TEXT NOT NULL,
  decision_digest TEXT NOT NULL,
  choice TEXT NOT NULL,
  channel TEXT NOT NULL,
  actor TEXT NOT NULL,
  issued_at REAL NOT NULL,
  expires_at REAL NOT NULL,
  state TEXT NOT NULL CHECK (
      state IN ('pending', 'reserved', 'consumed', 'expired', 'rejected')),
  consumed_at REAL,
  outcome TEXT
);
"""


def fixture(snapshot):
    with legacy_tables(snapshot) as tx:
        tx.executescript(LEGACY_CAPABILITY_DDL + connector_devices._DDL + push._DDL)
    records = {
        "notification_action_capabilities": [
            [hashlib.sha256(("fake-nonce-" + state).encode()).hexdigest(), "old-decision", "old-content-digest", "approve", "push", "old-owner",
             123.25, 124.5, state, None if state in {"pending", "reserved"} else 125.75, None]
            for state in ("pending", "reserved", "consumed", "expired", "rejected")],
        "connector_devices": [
            ["old-device", "historical public key", '{ "spacing":  1 }', "old-registration", "2020", "unparsed old expiry", "2021", "old-answer", "2022", "old-revocation"],
            ["unpaired-device", "second historical public key", "{}", "missing-registration", "2020", None, None, None, None, None]],
        "connector_pairing_challenges": [
            ["old-decision", "old-device", "fake-consumed-challenge", "2021", "2020", "approved"],
            ["pending-decision", "unpaired-device", "fake-pending-challenge", "2099", None, None]],
        "push_devices": [["fake-fingerprint", "fake-push-token", "old-phone", "old-bundle", "sandbox", "ios", "old-event", "2020"]],
        "push_send_state": [["apns", "unparsed historic summary", "2020"]],
    }
    with legacy_tables(snapshot) as tx, tx:
        for table, group in records.items():
            for values in group:
                tx.execute(f"INSERT INTO {table} VALUES(" + ",".join("?" for _ in values) + ")", values)
    with closing(Graph.open_readonly(snapshot)) as graph:
        return rows(graph.operational())


def preserved(admin, workspace):
    result = {table: [] for table in FIELDS}
    for table, archive in admin.execute("SELECT source_table,archive FROM agentos.security_history "
                                        "WHERE workspace_id=%s ORDER BY source_position", (workspace,)):
        result[table].append(archive["row"])
    return result


def prove(binaries):
    import psycopg

    with TemporaryDirectory(prefix="aos-security-") as directory, native_fixture(binaries) as (dsn, admin):
        root, source = Path(directory), Path(directory) / "closed.sqlite3"
        closed_graph(admin, dsn, source, "closed security source")
        captured, inventory = fixture(source)
        original = source.read_bytes()
        scope, reader, project, private = scoped_identity(admin, "security history")
        blobs = BlobStore(root / "blobs")
        def adopt(conn=admin, actor=scope, snapshot=source):
            return security_import.import_security(conn, snapshot, actor, anchor_project=project, blobs=blobs)
        rejected(StorageError, adopt)
        import_graph(admin, source, scope, node_projects={}, edge_projects={}, anchor_project=project, blobs=blobs)
        runtime_dsn = denied_import_roles(admin, dsn, scope, reader, project, adopt)
        before = recovery.verify(admin, scope.workspace, blobs)
        # The same security rows over a different graph: one more node.
        different = root / "different-graph.sqlite3"
        closed_graph(admin, dsn, different, "different security source",
                     lambda graph: graph.put_node("Event", {"kind": "different-source"}, {"creator": "fixture"}))
        assert fixture(different) == (captured, inventory)
        rejected(StorageError, lambda: adopt(snapshot=different))
        append = security_import.append
        def interrupted(*args, **kwargs):
            append(*args, **kwargs)
            raise RuntimeError("fixture security journal interrupted")
        with patch.object(security_import, "append", new=interrupted):
            rejected(RuntimeError, adopt)
        assert recovery.verify(admin, scope.workspace, blobs) == before
        assert not any(preserved(admin, scope.workspace).values())
        report = adopt()
        assert report["tables"] == inventory and not report["authority_activated"]
        assert preserved(admin, scope.workspace) == captured and source.read_bytes() == original
        after = recovery.verify(admin, scope.workspace, blobs)
        assert after["catalog"] == before["catalog"] and after["graph"] == before["graph"]
        rejected(StorageError, adopt)
        # Either private domain may precede the other; no credential is created here.
        credential_import.import_credentials(admin, source, scope, principal_mapping={}, anchor_project=project, blobs=blobs)
        after = recovery.verify(admin, scope.workspace, blobs)
        denied_runtime_history(runtime_dsn, scope, reader, "security_history")
        with admin.transaction():
            rejected(psycopg.errors.CheckViolation, lambda: admin.execute("UPDATE agentos.security_history SET activated=true"))
        secrets = [{"token_hash": value} for value in ("fake-push-token", "fake-consumed-challenge", "fake-pending-challenge")]
        private_storage(admin, dsn, runtime_dsn, scope, project, root / "privacy", blobs, secrets)
        with restored_native_fixture(binaries, admin, scope.workspace, root, blobs, after["security_history"]["references"]) as (restored, restored_blobs):
            assert preserved(restored, scope.workspace) == captured
            for statement in ("DELETE FROM agentos.security_history", "UPDATE agentos.security_history SET archive='{}'",
                              "UPDATE agentos.security_history SET archive=jsonb_set(archive,'{row,expires_at}','\"changed\"') "
                              "WHERE source_table='connector_devices'"):
                with restored.transaction():
                    restored.execute(statement)
                    rejected(StorageError, lambda: verify(restored, scope.workspace, restored_blobs))
                    raise psycopg.Rollback()
            assert recovery.verify(restored, scope.workspace, restored_blobs) == after
        variants(admin, dsn, root, source, blobs, captured)
        return {"exact_device_capability_and_delivery_state_preserved": True,
                "expiry_consumption_revocation_and_raw_metadata_unchanged": True,
                "runtime_access_and_activation_refused": True, "secrets_excluded_from_blobs_journal_and_exports": True,
                "rollback_and_single_concurrent_import": True, "absent_and_empty_tables_distinguished": True,
                "cold_restore_and_drift_detection": True, "credentials_then_security_or_reverse": True,
                "production_connected": False, "providers_invoked": False}


def variants(admin, dsn, root, source, blobs, captured):
    import psycopg

    scope, _, project, _ = scoped_identity(admin, "concurrent security import")
    import_graph(admin, source, scope, node_projects={}, edge_projects={}, anchor_project=project, blobs=blobs)
    def race(_):
        with psycopg.connect(dsn, autocommit=True) as conn:
            try:
                security_import.import_security(conn, source, scope, anchor_project=project, blobs=blobs)
                return True
            except StorageError as exc:
                assert str(exc) == "storage.security_target_not_empty"
                return False
    with ThreadPoolExecutor(max_workers=2) as workers:
        assert sum(workers.map(race, range(2))) == 1
    for present in (False, True):
        snapshot = root / f"empty-{present}.sqlite3"
        closed_graph(admin, dsn, snapshot, f"closed empty security source {present}")
        if present:
            fixture(snapshot)
            with legacy_tables(snapshot) as tx, tx:
                for table in reversed(FIELDS):
                    tx.execute(f"DELETE FROM {table}")
        actor, _, anchor, _ = scoped_identity(admin, f"empty security {present}")
        import_graph(admin, snapshot, actor, node_projects={}, edge_projects={}, anchor_project=anchor, blobs=blobs)
        def adopt():
            return security_import.import_security(admin, snapshot, actor, anchor_project=anchor, blobs=blobs)
        report = adopt()
        assert report["tables"] == {table: {"present": present, "rows": 0} for table in FIELDS}
        rejected(StorageError, adopt)
    for table, group in captured.items():
        rejected(StorageError, lambda: validate(table, {**group[0], "unknown": "not exported"}))
        rejected(StorageError, lambda: validate(table, {**group[0], FIELDS[table].split()[0]: None}))
    import sqlite3
    with closing(sqlite3.connect(":memory:")) as unsupported:
        unsupported.row_factory = sqlite3.Row
        unsupported.execute("CREATE TABLE push_send_state(channel TEXT,summary TEXT,recorded_at TEXT)")
        unsupported.execute("INSERT INTO push_send_state VALUES('apns',?,'2020')", (b"unsupported blob",))
        rejected(StorageError, lambda: rows(unsupported))
        unsupported.execute("UPDATE push_send_state SET summary='historical text'")
        unsupported.execute("INSERT INTO push_send_state SELECT * FROM push_send_state")
        rejected(StorageError, lambda: rows(unsupported))
        unsupported.execute("ALTER TABLE push_send_state ADD COLUMN unknown TEXT")
        rejected(StorageError, lambda: rows(unsupported))


if __name__ == "__main__":
    proof_cli(prove, __doc__)
