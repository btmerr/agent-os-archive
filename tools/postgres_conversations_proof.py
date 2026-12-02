#!/usr/bin/env python3
"""Exercise exact conversation roots, scoped associations and cold replay locally."""

import argparse
import json
from pathlib import Path
import sys
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agentos.graph import GraphError
from agentos.storage.conversations import ConversationStore, comparison
from agentos.storage.database import Database, Scope, StorageError
from agentos.storage.graph import GraphStore
from agentos.storage.identity import IdentityAdmin
from tools.postgres_rehearsal import native_fixture
from tools.postgres_core_proof import rejected


def prove(binaries):
    import psycopg
    from psycopg.conninfo import make_conninfo

    with native_fixture(binaries) as (dsn, admin):
        identity = IdentityAdmin(admin)
        workspace = identity.workspace("conversation fixture")
        person = identity.person(workspace, "fixture")
        principal = identity.principal(workspace, person, provider="fixture", subject="writer")
        project = identity.project(workspace, "first")
        other = identity.project(workspace, "second")
        identity.membership(workspace, project, principal, "owner")
        identity.membership(workspace, other, principal, "owner")
        runtime = Database(make_conninfo(dsn, user="aos_runtime"))
        scope = Scope(workspace, principal)
        try:
            store = ConversationStore(runtime)
            with runtime.transaction(scope) as conn:
                graph = GraphStore(conn, scope, project)
                root = graph.put_node("Conversation", {"turn": 0}, {"creator": "fixture"})
                current = root
                for turn in range(1, 301):
                    successor = graph.put_node("Conversation", {"turn": turn}, {"creator": "fixture"})
                    graph.put_edge(successor.id, current.id, "supersedes")
                    current = successor
                mission = graph.put_node("Mission", {"goal": "fixture"}, {"creator": "fixture"})
                graph.put_edge(current.id, mission.id, "proposes")
                private = GraphStore(conn, scope, other).put_node("Conversation", {}, {"creator": "fixture"})
                rejected(GraphError, lambda: graph.put_edge(current.id, private.id, "supersedes"))
            rejected(StorageError, lambda: store.bind(scope, project, root.id, mission.id, expected_version=-1, key="wrong-proposal"))
            with patch("agentos.storage.conversations.append", side_effect=RuntimeError("journal failure")):
                rejected(RuntimeError, lambda: store.bind(scope, project, current.id, mission.id, expected_version=-1, key="first"))
            assert store.get(scope, project, root.id) is None
            bound = store.bind(scope, project, current.id, mission.id, expected_version=-1, key="first")
            assert bound["conversation_root"] == root.id and bound["revision_id"] == current.id
            assert store.bind(scope, project, current.id, mission.id, expected_version=-1, key="first") == bound
            rejected(StorageError, lambda: store.bind(scope, project, current.id, None, expected_version=-1, key="stale"))
            with admin.transaction():
                admin.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
                assert comparison(admin, workspace)["equal"]
            identity.membership(workspace, project, principal, "reader")
            rejected(psycopg.errors.InsufficientPrivilege,
                     lambda: store.bind(scope, project, current.id, None, expected_version=0, key="reader"))
            assert store.get(scope, project, root.id)["mission_id"] == mission.id
            identity.remove_membership(workspace, project, principal)
            with runtime.transaction(scope) as conn:
                assert conn.execute("SELECT count(*) AS n FROM conversation_bindings").fetchone()["n"] == 0
        finally:
            runtime.close()
        return {"schema": "agentos.conversation-storage-proof.v1", "exact_root_after_300_revisions": True,
                "missing_proposal_and_stale_version_denied": True, "atomic_journal_rollback": True,
                "cross_project_lineage_denied": True, "reader_cannot_write": True,
                "cold_replay_equal": True, "production_connected": False}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--postgres-bin", type=Path, required=True)
    print(json.dumps(prove(parser.parse_args().postgres_bin), indent=2))
