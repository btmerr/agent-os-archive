"""Disposable native terminal-notification enqueue; provider calls are forbidden."""

from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentos.attention import Notifier
from agentos.graph import GraphError
from agentos.storage import notification_pending, schema
from agentos.storage.blobs import BlobStore
from agentos.storage.database import Database, Scope, StorageError
from agentos.storage.graph import GraphStore
from agentos.storage.notification_pending import pending
from agentos.storage.identity import IdentityAdmin
from agentos.storage.project_graph import ProjectGraph
from agentos.storage.query_pages import complete_rows
from agentos.storage.workflow import WorkflowStore
from agentos.workflow import WorkflowCommand, ObservedEvent
from tools.postgres_core_proof import rejected
from tools.postgres_rehearsal import native_fixture, scoped_identity, mission_services, restored_native_fixture, proof_cli


def draft(service, label):
    graph = service.graph
    store = WorkflowStore(graph.database)
    store.create(graph.scope, graph.project, mission_id=label, goal=label, key=label)
    run = graph.put_node("Run", {"engine": "fixture"}, {"creator": "fixture"})
    graph.put_edge(label, run.id, "executed_as")
    for version, (state, trigger) in enumerate((("APPROVED", "approve"), ("RUNNING", "launch"),
            ("VERIFYING", "verify_begin"), ("REVIEWING", "review_begin"), ("DRAFT_READY", "delivered"))):
        request = WorkflowCommand if version == 0 else ObservedEvent
        store.apply(graph.scope, graph.project, request(mission_id=label, to_state=state, trigger=trigger,
            expected_version=version, run_id=run.id), key=f"{label}:{version}")
    queue = service._workflow_effect_queue
    while row := queue.claim():
        if row["effect"] == "notify_terminal":
            return graph.require(label), row
        queue.complete(row, {"fixture_local_effect": True})
    raise AssertionError("missing fixture notification intent")


# The pending() query before version 32, kept as its full-history fallback.
PREVIOUS_PENDING_SHA256 = "e0e2603d48ef661d29da3d289dadc7699ef3b4c2ca0a9731d9b4cd1caa54da28"
HISTORY_CHANNEL = "history"


def queue(tx, member, enqueued_at=0.0, channel=HISTORY_CHANNEL, **extra):
    return tx.put_node("Receipt", {"effect": "state_notification", "channel": channel, "member_id": member,
        "mission": None, "state": None, "transition": member, "title": "History", "body": "History",
        "enqueued_at": enqueued_at, **extra}, {"creator": "fixture"})


def attempt(tx, *members, effect="notification_digest_attempt"):
    return tx.put_node("Receipt", {"effect": effect, "channel": HISTORY_CHANNEL, "members": list(members)},
                       {"creator": "fixture"})


def selected(graph):
    """pending() and the previous query in one transaction, plus the SQL pending() ran."""
    scope = (graph.scope.workspace, graph.project)
    previous = notification_pending.RECEIPTS + notification_pending.HISTORY + notification_pending.ELIGIBLE.replace(
        "{live_pass}", notification_pending.LIVE_PASS[False], 1)
    assert sha256(previous.encode()).hexdigest() == PREVIOUS_PENDING_SHA256
    ran = []
    def capture(connection, query, params=()):
        ran.append((query, params))
        return complete_rows(connection, query, params)
    # Inside a caller's graph transaction this nests and shares its connection.
    with graph.database.transaction(graph.scope) as conn:
        with patch.object(notification_pending, "complete_rows", capture):
            current = [(m["receipt_id"], m["member_id"]) for m in
                       pending(GraphStore(conn, graph.scope, graph.project, project_only=True), HISTORY_CHANNEL)]
        reference = [(row["id"], row["member_id"]) for row in complete_rows(conn, previous,
            (*scope, HISTORY_CHANNEL, HISTORY_CHANNEL, HISTORY_CHANNEL, *scope, *scope, *scope, *scope))]
        assert current == reference, (current, reference)
        query, params = ran[-1]
        plan = None
        if query.startswith(notification_pending.UNATTEMPTED):
            plan = conn.execute("EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + query, params).fetchone()["QUERY PLAN"][0]["Plan"]
        return current, query, plan


def receipt_reads(plan):
    """Recorded Receipt rows the plan read from graph_nodes, including filtered ones."""
    own = 0
    if plan.get("Relation Name") == "graph_nodes" and plan.get("Alias") == "receipt":
        own = round((plan["Actual Rows"] + plan.get("Rows Removed by Filter", 0)
                     + plan.get("Rows Removed by Index Recheck", 0)) * plan["Actual Loops"])
    return own + sum(receipt_reads(child) for child in plan.get("Plans", []))


def recorded(admin, workspace):
    return [admin.execute(f"SELECT project_id,channel,{columns} FROM agentos.{table} WHERE workspace_id=%s "
                          f"ORDER BY project_id,channel,{columns}", (workspace,)).fetchall()
            for table, columns in (("notification_attempted", "member_id"),
                                   ("notification_unattempted", "receipt_id,member_id"))]


def history_receipts(admin, graph):
    return admin.execute("SELECT count(*) FROM agentos.graph_nodes WHERE workspace_id=%s AND project_id=%s "
        "AND type='Receipt' AND query_payload->>'channel'=%s",
        (graph.scope.workspace, graph.project, HISTORY_CHANNEL)).fetchone()[0]


def pending_record(graph, private, admin):
    """pending() reads only unattempted members and equals the previous full-history query."""
    import psycopg
    with graph.transaction() as tx:
        for number in range(21):
            queue(tx, f"a-{number}")
            attempt(tx, {"member_id": f"a-{number}"} if number % 2 else f"a-{number}")
        attempt(tx, "a-0", {"member_id": "a-1"}, None, 7, effect="notification_digest")
        queue(tx, "dup-0")
        queue(tx, "dup-0")
        attempt(tx, {"member_id": "dup-0"})
        queue(tx, "legacy-0")
        queue(tx, "legacy-1")
        tx.put_node("Receipt", {"effect": "notification_digest_backoff", "channel": HISTORY_CHANNEL}, {"creator": "fixture"})
        queue(tx, "legacy-0")
    small_history = history_receipts(admin, graph)
    assert small_history == 50, small_history
    with graph.transaction() as tx:
        queue(tx, "p-2", 200.0, mission="pending-mission", state="QUEUED")
        queue(tx, "p-3", 100.0, mission="pending-mission", state="QUEUED")
        queue(tx, "p-1", 300.0)
        queue(tx, "p-dup", 400.0)
        queue(tx, "p-dup", 400.0)
        queue(tx, "", 500.0, transition="computed")
        queue(tx, "other-channel", channel="other")
    private.put_node("Receipt", {"effect": "state_notification", "channel": HISTORY_CHANNEL, "member_id": "private",
                                 "enqueued_at": 0.0}, {"creator": "fixture"})
    candidates = admin.execute("SELECT count(*) FROM agentos.notification_unattempted WHERE workspace_id=%s "
        "AND project_id=%s AND channel=%s", (graph.scope.workspace, graph.project, HISTORY_CHANNEL)).fetchone()[0]
    expected = ["p-3", "p-1", "p-dup", "p-dup", ":None:computed"]
    small, _, plan = selected(graph)
    assert [member for _, member in small] == expected and candidates == 6, (small, candidates)
    small_reads = receipt_reads(plan)
    with graph.transaction() as tx:
        for number in range(2500):
            queue(tx, f"h-{number}")
            attempt(tx, {"member_id": f"h-{number}"} if number % 2 else f"h-{number}")
            if number % 100 == 0:
                attempt(tx, f"h-{number}", {"member_id": f"h-{number + 1}"}, effect="notification_digest")
                queue(tx, f"h-{number}")
    large_history = history_receipts(admin, graph) - small_history - candidates
    assert large_history >= 5000, large_history
    with admin.transaction():
        for table in ("graph_nodes", "notification_attempted", "notification_unattempted"):
            admin.execute("ANALYZE agentos." + table)
    large, _, plan = selected(graph)
    large_reads = receipt_reads(plan)
    assert large == small and small_reads == large_reads == candidates, (small_reads, large_reads, candidates)
    with graph.database.transaction(graph.scope) as conn:
        rejected(psycopg.errors.InsufficientPrivilege, lambda: conn.execute(
            "DELETE FROM notification_unattempted WHERE workspace_id=%s", (graph.scope.workspace,)))
    # The upgrade backfill rebuilds the same record the trigger maintained.
    maintained = recorded(admin, graph.scope.workspace)
    with admin.transaction():
        for table in ("notification_unattempted", "notification_attempted"):
            admin.execute("DELETE FROM agentos." + table)
        # Every version from 32 up: install re-runs only a missing suffix (2026-11-07,
        # PR 1577's version 33 left 1..31 and 33, which install refuses as a mismatch).
        admin.execute("DELETE FROM agentos.schema_versions WHERE version>=32")
        schema.install(admin, runtime_role="aos_runtime")
    assert admin.execute("SELECT version,digest FROM agentos.schema_versions ORDER BY version").fetchall() == schema.expected_versions()
    assert recorded(admin, graph.scope.workspace) == maintained
    assert selected(graph)[0] == large
    # A Receipt without a query document selects the unchanged full-history query.
    class Discard(Exception):
        pass
    # Only a write that bypasses the document trigger leaves one out: since
    # schema version 42 a record with U+0000 has a document too.
    admin.execute("ALTER TABLE agentos.graph_nodes DISABLE TRIGGER graph_query_documents")
    try:
        with graph.transaction() as tx:
            tx.put_node("Receipt", {"effect": "unrelated"}, {"creator": "fixture"})
            fallback, query, _ = selected(graph)
            assert fallback == large and not query.startswith(notification_pending.UNATTEMPTED)
            assert sha256(query.encode()).hexdigest() == PREVIOUS_PENDING_SHA256
            raise Discard()
    except Discard:
        pass
    finally:
        admin.execute("ALTER TABLE agentos.graph_nodes ENABLE TRIGGER graph_query_documents")
    return {"history_receipts": {"small": small_history, "large": large_history},
            "recorded_receipt_reads": {"small": small_reads, "large": large_reads}, "unattempted_members": candidates}


RETIRED_CHANNEL = "retired"


def retirement(service, admin, mission):
    """One application-role withdrawal pass retires hundreds of stale members by Receipt coverage."""
    from agentos.storage import notification_delivery
    graph, channel = service.graph, Mock(channel_id=RETIRED_CHANNEL, background_delivery=False)
    scope = (graph.scope.workspace, graph.project)

    def unattempted():
        return [row[0] for row in admin.execute("SELECT member_id FROM agentos.notification_unattempted "
            "WHERE workspace_id=%s AND project_id=%s AND channel=%s ORDER BY receipt_id", (*scope, RETIRED_CHANNEL))]

    def nodes():
        return admin.execute("SELECT count(*) FROM agentos.graph_nodes WHERE workspace_id=%s AND project_id=%s",
                             scope).fetchone()[0]

    def selected():
        with graph.transaction() as tx:
            return [member["member_id"] for member in pending(tx, RETIRED_CHANNEL)]

    with graph.transaction() as tx:
        answered = tx.put_node("Decision", {"title": "answered"}, {"creator": "fixture"})
        tx.put_edge(tx.put_node("Answer", {"choice": "approve"}, {"creator": "fixture"}).id, answered.id, "answers")
        stale = [queue(tx, f"answered-{number}", channel=RETIRED_CHANNEL, decision=answered.id).id
                 for number in range(300)]
        stale += [queue(tx, f"left-{number}", channel=RETIRED_CHANNEL, mission=mission.id, state="FAILED").id
                  for number in range(20)]
        eligible = [queue(tx, f"eligible-{number}", float(number), channel=RETIRED_CHANNEL) for number in range(3)]
        open_decision = tx.put_node("Decision", {"title": "open"}, {"creator": "fixture"})
        eligible.append(queue(tx, "open", 3.0, channel=RETIRED_CHANNEL, decision=open_decision.id))
        missing = queue(tx, "missing-decision", channel=RETIRED_CHANNEL, decision="01MISSINGDECISION")
    eligible = [node.payload["member_id"] for node in eligible]
    assert len(stale) <= notification_delivery.WITHDRAWAL_BATCH
    assert len(unattempted()) == len(stale) + len(eligible) + 1
    assert selected() == eligible
    queued = admin.execute("SELECT id FROM agentos.graph_nodes WHERE workspace_id=%s AND project_id=%s "
        "AND type='Receipt' AND query_payload->>'channel'=%s ORDER BY id", (*scope, RETIRED_CHANNEL)).fetchall()
    before = nodes()
    receipt = notification_delivery.withdraw(service.notifier, channel, 100.0)
    assert receipt.payload["delivery_semantics"] == "withdrawn" and receipt.payload["count"] == len(stale)
    assert sorted(member["receipt_id"] for member in receipt.payload["members"]) == sorted(stale)
    assert unattempted() == eligible + [missing.payload["member_id"]], unattempted()
    assert selected() == eligible
    assert nodes() == before + 1
    # Coverage only: every queued Receipt and its graph history remains.
    assert admin.execute("SELECT id FROM agentos.graph_nodes WHERE workspace_id=%s AND project_id=%s "
        "AND type='Receipt' AND query_payload->>'channel'=%s AND id<>%s ORDER BY id",
        (*scope, RETIRED_CHANNEL, receipt.id)).fetchall() == queued
    assert notification_delivery.withdraw(service.notifier, channel, 100.0) is None
    restarted = Notifier(graph, channels=[channel], now=lambda: 100.0)
    try:
        assert notification_delivery.withdraw(restarted, channel, 100.0) is None
    finally:
        restarted.close()
    assert nodes() == before + 1 and selected() == eligible
    channel.deliver_notification.assert_not_called()
    return {"withdrawn": len(stale), "eligible": len(eligible), "missing_evidence_kept": 1,
            "withdrawal_receipts": 1, "second_pass_receipts": 0}


def prove(binaries):
    import psycopg
    from psycopg.conninfo import make_conninfo
    from agentos.storage import recovery

    with TemporaryDirectory(prefix="aos-notification-") as directory, native_fixture(binaries) as (dsn, admin):
        root = Path(directory)
        scope, reader, project, private = scoped_identity(admin, "notification enqueue")
        database = Database(make_conninfo(dsn, user="aos_runtime"))
        host = IdentityAdmin(admin).host(scope.workspace, "fixture")
        try:
            with mission_services(database, scope, reader, project, host, root) as (service, reading):
                channel = Mock(channel_id="fixture", background_delivery=False)
                service.notifier = Notifier(service.graph, channels=[channel], now=lambda: 100.0)
                reading.notifier = Notifier(reading.graph, channels=[channel], now=lambda: 100.0)
                mission, claim = draft(service, "queued")
                note = {"state": "DRAFT_READY", "transition": claim["effect_id"], "title": "Fixture",
                        "body": "Review the fixture", "workflow_effect_id": claim["effect_id"], "_workflow_claim": claim}
                def enqueue(notifier=service.notifier, notification=note):
                    notifier.notify_state(mission, notification)
                rejected(psycopg.errors.InsufficientPrivilege, lambda: enqueue(reading.notifier))
                hidden = Notifier(ProjectGraph(database, scope, private), channels=[channel])
                rejected(GraphError, lambda: enqueue(hidden))
                for mutation in ({"state": "FAILED"}, {"transition": "wrong"}, {"_workflow_claim": None},
                        {"_workflow_claim": {**claim, "claim_owner": str(uuid4())}},
                        {"_workflow_claim": {**claim, "claim_version": -1}}):
                    rejected(StorageError, lambda: enqueue(notification={**note, **mutation}))
                before = service.graph.mutation_token()
                with patch.object(GraphStore, "put_edge", side_effect=RuntimeError("fixture receipt edge failed")):
                    rejected(RuntimeError, enqueue)
                assert service.graph.mutation_token() == before
                with ThreadPoolExecutor(max_workers=3) as pool:
                    list(pool.map(lambda _: enqueue(), range(3)))
                receipts = [n for _, n in service.graph.neighbors(mission.id, edge_type="receipt_of", direction="in")
                            if n.payload.get("effect") == "state_notification"]
                assert len(receipts) == 1 and receipts[0].payload["queued"]
                assert "_workflow_claim" not in receipts[0].payload
                result = service._dispatch_effect_notify_terminal(claim, {"state": "DRAFT_READY", "prior_state": "REVIEWING"})
                assert result["provider_delivery_semantics"] == "single_attempt"
                assert len([n for _, n in service.graph.neighbors(mission.id, edge_type="receipt_of", direction="in")
                            if n.payload.get("effect") == "state_notification"]) == 1
                service._workflow_effect_queue.complete(claim, {"local_enqueue": "committed", "provider_delivery": "pending"})
                enqueue()  # completed local effect cannot create another notification
                channel.deliver_notification.assert_not_called()
                channel.deliver.assert_not_called()
                record = pending_record(service.graph, ProjectGraph(database, scope, private), admin)
                retired = retirement(service, admin, mission)
                for label, fence in (("expired", False), ("fenced", True)):
                    next_mission, next_claim = draft(service, label)
                    if fence:
                        recovery.fence_project(database, scope, project, reason="fixture recovery")
                    else:
                        from tests.support import wait_until
                        effects = service._workflow_effect_queue.store
                        effects.renew(scope, project, next_claim['id'], next_claim['claim_token'], lease_seconds=1)
                        assert wait_until(lambda: next_claim['id'] in {row['id'] for row in effects.unresolved(scope, project)}, timeout=5)
                    rejected(StorageError, lambda: service.notifier.notify_state(next_mission,
                        {**note, "transition": next_claim["effect_id"], "workflow_effect_id": next_claim["effect_id"], "_workflow_claim": next_claim}))
                blobs = BlobStore(root / "blobs")
                with restored_native_fixture(binaries, admin, scope.workspace, root, blobs, []) as (restored, restored_blobs):
                    assert recovery.verify(restored, scope.workspace, restored_blobs)["healthy"]
                return {"native_workflow_notification_enqueue_atomic": True, "duplicate_enqueue_and_callback_replay_deduplicated": True,
                        "wrong_scope_binding_expired_and_restored_claims_refused": True, "receipt_edge_rollback": True,
                        "cold_restore": True, "providers_invoked": False, "production_connected": False,
                        "pending_equals_previous_query": True, "backfill_equals_trigger": True,
                        "missing_query_document_falls_back": True, "pending_record": record,
                        "stale_member_retirement": retired}
        finally:
            database.close()


if __name__ == "__main__":
    proof_cli(prove, __doc__)
