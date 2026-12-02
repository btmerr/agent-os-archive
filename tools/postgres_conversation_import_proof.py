#!/usr/bin/env python3
"""Prove conversation import and recovery with disposable PostgreSQL fixtures."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agentos.storage import legacy, recovery
from agentos.storage.blobs import BlobStore
from agentos.storage.conversation_import import import_conversations
from agentos.storage.conversations import ConversationStore, comparison
from agentos.storage.database import Database, Scope, StorageError
from agentos.storage.project_graph import ProjectGraph
from agentos.storage.report_snapshot import export_snapshot
from tools.postgres_core_proof import rejected
from tools.postgres_rehearsal import native_fixture, scoped_identity, restored_native_fixture


def fixture(graph, path, extended):
    """Export a native graph, then add the closed legacy navigation table beside it.

    History Events have the shape the retired SQLite conversation writer
    recorded. ``extended`` is the same archive with one more graph Event.
    """
    rows = {}

    def record(kind, current, revision):
        event = graph.put_node("Event", {"schema": "agentos.conversation-history.v1", "kind": kind,
                                         "revision_id": revision, "prior": rows.get(current["conversation_root"]),
                                         "current": current},
                               {"creator": "agentos.conversation", "conversation": current["conversation_root"]})
        graph.put_edge(revision or current["conversation_root"], event.id, "produced")
        rows[current["conversation_root"]] = current

    def bind(root, revision, mission, at):
        record("conversation.bound", {"conversation_root": root, "mission_id": mission, "updated_at": at}, revision)

    known = graph.put_node("Conversation", {"turn": 0}, {"creator": "fixture"})
    current = known
    with graph.transaction() as tx:
        for turn in range(1, 301):
            successor = tx.put_node("Conversation", {"turn": turn}, {"creator": "fixture"})
            tx.put_edge(successor.id, current.id, "supersedes")
            current = successor
    mission = graph.put_node("Mission", {"goal": "known revision"}, {"creator": "fixture"})
    graph.put_edge(current.id, mission.id, "proposes")
    bind(known.id, current.id, mission.id, "2024-01-02T03:04:05.123456-07:00")
    newer = graph.put_node("Conversation", {"turn": 301}, {"creator": "fixture"})
    graph.put_edge(newer.id, current.id, "supersedes")
    cleared = graph.put_node("Conversation", {"turn": 0}, {"creator": "fixture"})
    graph.put_edge(cleared.id, mission.id, "proposes")
    bind(cleared.id, cleared.id, mission.id, "2024-01-01T00:00:00Z")
    bind(cleared.id, cleared.id, None, "2024-01-02T00:00:00Z")
    blank = graph.put_node("Conversation", {}, {"creator": "fixture"})
    # The baseline migration recorded this row; its root is not a revision claim.
    record("conversation.baseline", {"conversation_root": blank.id, "mission_id": None,
                                     "updated_at": "2024-01-03T00:00:00Z"}, None)
    old = graph.put_node("Conversation", {}, {"creator": "fixture", "private": True})
    old_revision = graph.put_node("Conversation", {"turn": 1}, {"creator": "fixture", "private": True})
    old_mission = graph.put_node("Mission", {"goal": "unknown current revision"}, {"creator": "fixture", "private": True})
    graph.put_edge(old_revision.id, old.id, "supersedes")
    graph.put_edge(old_revision.id, old_mission.id, "proposes")
    # A legacy row written after the baseline, with no recorded history.
    rows[old.id] = {"conversation_root": old.id, "mission_id": old_mission.id, "updated_at": "2024-01-04T00:00:00Z"}
    export_snapshot(None, path, graph=graph)
    graph.put_node("Event", {"kind": "extra history"}, {"creator": "fixture"})
    export_snapshot(None, extended, graph=graph)
    for target in (path, extended):
        with closing(sqlite3.connect(target)) as conn:
            conn.execute("CREATE TABLE conversations(conversation_root TEXT PRIMARY KEY,mission_id TEXT,updated_at TEXT NOT NULL)")
            conn.executemany("INSERT INTO conversations VALUES(:conversation_root,:mission_id,:updated_at)", rows.values())
            conn.commit()
    with closing(sqlite3.connect(path)) as conn:
        conn.row_factory = sqlite3.Row
        nodes = {row["id"]: bool(json.loads(row["provenance"]).get("private")) for row in conn.execute("SELECT id,provenance FROM nodes")}
        edges = {row["id"]: nodes[row["src"]] for row in conn.execute("SELECT id,src FROM edges")}
        source_rows = {row["conversation_root"]: dict(row) for row in conn.execute("SELECT * FROM conversations")}
    return {"known": known.id, "recorded": current.id, "newer": newer.id, "mission": mission.id,
            "cleared": cleared.id, "blank": blank.id, "legacy": old.id, "legacy_mission": old_mission.id}, nodes, edges, source_rows


def prove(binaries):
    import psycopg
    from psycopg.conninfo import make_conninfo

    with TemporaryDirectory(prefix="aos-conversation-import-") as directory, native_fixture(binaries) as (dsn, admin):
        root = Path(directory)
        snapshot, extended = root / "closed.sqlite3", root / "graph.sqlite3"
        runtime_dsn = make_conninfo(dsn, user="aos_runtime")
        origin, _, origin_project, _ = scoped_identity(admin, "conversation source")
        source_database = Database(runtime_dsn)
        try:
            refs, node_groups, edge_groups, source_rows = fixture(
                ProjectGraph(source_database, origin, origin_project), snapshot, extended)
        finally:
            source_database.close()
        source_hash = hashlib.sha256(snapshot.read_bytes()).hexdigest()
        blobs = BlobStore(root / "bodies")
        scope, reader, project, private = scoped_identity(admin, "conversation import")
        workspace, principal = scope.workspace, scope.principal
        mapping = {r: private if r == refs["legacy"] else project for r in source_rows}
        def adopt(conn=admin, projects=mapping, actor=scope, source=snapshot):
            return import_conversations(conn, source, actor, conversation_projects=projects, blobs=blobs)
        rejected(StorageError, adopt)
        graph_import = legacy.import_graph(admin, snapshot, scope,
            node_projects={node: private if group else project for node, group in node_groups.items()},
            edge_projects={edge: private if group else project for edge, group in edge_groups.items()},
            anchor_project=project, blobs=blobs)
        head = admin.execute("SELECT position,hash FROM agentos.journal_heads WHERE workspace_id=%s", (workspace,)).fetchone()
        rejected(StorageError, lambda: adopt(projects={}))
        rejected(StorageError, lambda: adopt(projects={**mapping, "extra": project}))
        rejected(StorageError, lambda: adopt(projects={**mapping, refs["legacy"]: project}))
        rejected(psycopg.errors.InsufficientPrivilege, lambda: adopt(actor=Scope(workspace, reader)))
        rejected(psycopg.errors.InsufficientPrivilege, lambda: adopt(actor=Scope(uuid4(), principal)))
        with psycopg.connect(runtime_dsn, autocommit=True) as runtime:
            rejected(StorageError, lambda: adopt(conn=runtime))
        rejected(StorageError, lambda: adopt(source=extended))
        for variant, change in (("schema", ("ALTER TABLE conversations ADD COLUMN unknown TEXT",)),
                                ("history", ("UPDATE conversations SET updated_at='2024-01-01T00:00:00Z' "
                                             "WHERE conversation_root=?", (refs["known"],)))):
            changed = root / (variant + ".sqlite3")
            changed.write_bytes(snapshot.read_bytes())
            with closing(sqlite3.connect(changed)) as conn:
                conn.execute(*change)
                conn.commit()
            rejected(StorageError, lambda: adopt(source=changed))
        with patch("agentos.storage.conversation_import.comparison", return_value={"equal": False}):
            rejected(StorageError, adopt)
        assert admin.execute("SELECT count(*) FROM agentos.conversation_bindings").fetchone()[0] == 0
        assert admin.execute("SELECT position,hash FROM agentos.journal_heads WHERE workspace_id=%s", (workspace,)).fetchone() == head
        def contender(_):
            with psycopg.connect(dsn, autocommit=True) as conn:
                try:
                    return adopt(conn=conn)
                except StorageError as exc:
                    assert str(exc) == "storage.legacy_conversation_target_not_empty"
                    return None
        with ThreadPoolExecutor(max_workers=2) as workers:
            results = list(workers.map(contender, range(2)))
        assert sum(result is not None for result in results) == 1
        report = next(result for result in results if result is not None)
        assert report["rows"] == 4 and report["uncovered_legacy_rows"] == [refs["legacy"]]
        assert set(report["unknown_revision_roots"]) == {refs["legacy"], refs["blank"]}
        archived = [blobs.read_json(ref) for ref in report["source_archives"]]
        assert {a["row"]["conversation_root"]: a["row"] for a in archived} == source_rows
        assert not report["work_launched"] and not report["service_ready"]
        assert admin.execute("SELECT count(*) FROM agentos.missions").fetchone()[0] == 0
        assert admin.execute("SELECT count(*) FROM agentos.effects").fetchone()[0] == 0
        assert hashlib.sha256(snapshot.read_bytes()).hexdigest() == source_hash
        database = Database(runtime_dsn)
        try:
            store = ConversationStore(database)
            known = store.get(scope, project, refs["known"])
            assert known["revision_id"] == refs["recorded"] and known["mission_id"] == refs["mission"]
            assert known["updated_at"] == "2024-01-02T10:04:05.123456+00:00" and known["version"] == 0
            assert store.get(scope, private, refs["legacy"])["revision_id"] is None
            assert store.get(scope, private, refs["legacy"])["mission_id"] == refs["legacy_mission"]
            assert store.get(scope, project, refs["cleared"])["mission_id"] is None
            assert store.get(scope, project, refs["blank"])["revision_id"] is None
            reader_scope = Scope(workspace, reader)
            assert store.get(reader_scope, project, refs["known"]) == known
            rejected(psycopg.errors.InsufficientPrivilege, lambda: store.get(reader_scope, private, refs["legacy"]))
            rejected(psycopg.errors.InsufficientPrivilege,
                     lambda: store.bind(reader_scope, project, refs["newer"], expected_version=0, key="denied"))
            rejected(StorageError, lambda: store.bind(scope, project, refs["newer"], expected_version=-1, key="stale"))
            assert recovery.verify(admin, workspace, blobs)["healthy"]
            bound = store.bind(scope, project, refs["newer"], expected_version=0, key="later")
            assert bound["version"] == 1 and bound["revision_id"] == refs["newer"] and bound["mission_id"] is None
            assert store.bind(scope, project, refs["newer"], expected_version=0, key="later") == bound
            with admin.transaction():
                admin.execute("UPDATE agentos.conversation_bindings SET revision_id=NULL WHERE conversation_root=%s", (refs["known"],))
                assert not comparison(admin, workspace)["equal"]
                raise psycopg.Rollback()
        finally:
            database.close()
        with restored_native_fixture(binaries, admin, workspace, root, blobs,
                [graph_import["manifest_ref"], *report["source_archives"]]) as (restored, restored_blobs):
            # Even replaced navigation still requires its original source evidence.
            historical = next(ref for ref in report["source_archives"] if blobs.read_json(ref)["row"]["conversation_root"] == refs["known"])
            path = restored_blobs.path(historical["sha256"])
            saved = path.read_bytes()
            path.unlink()
            rejected(StorageError, lambda: recovery.verify(restored, workspace, restored_blobs))
            path.write_bytes(saved + b"corrupt")
            rejected(StorageError, lambda: recovery.verify(restored, workspace, restored_blobs))
        return {"schema": "agentos.conversation-import-proof.v1", "rows": 4,
                "recorded_revision_preserved_after_301_revisions": True, "unknown_revision_not_inferred": True,
                "exact_source_rows_retained": True, "scope_schema_and_history_denials": True,
                "atomic_rollback": True, "one_concurrent_import_winner": True, "source_unchanged": True,
                "no_mission_adoption_or_effects": True, "later_binding_and_retry": True,
                "logical_restore_equal": True, "missing_and_corrupt_old_archives_refused": True,
                "production_connected": False}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--postgres-bin", type=Path, required=True)
    print(json.dumps(prove(parser.parse_args().postgres_bin), indent=2))
