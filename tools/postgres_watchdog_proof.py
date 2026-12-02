"""Disposable native watchdog warnings; no engine, GitHub or notification provider."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
import sys
import time
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentos.attention import Notifier
from agentos.storage import recovery
from agentos.storage.blobs import BlobStore
from agentos.storage.database import Database, StorageError
from agentos.storage.identity import IdentityAdmin
from agentos.storage.integrity_background import check_held_cursor_read, check_observation_worker
from agentos.storage.project_graph import ProjectGraph
from agentos.storage.watchdog import observations
from agentos.storage.workflow import WorkflowStore, creation_body, record_creation
from agentos.workflow import WorkflowCommand, ObservedEvent
from tools.postgres_core_proof import rejected
from tools.postgres_rehearsal import native_fixture, scoped_identity, mission_services, restored_native_fixture, proof_cli


def mission(graph, state):
    store = WorkflowStore(graph.database)
    identity = f"watchdog-{state}"
    store.create(graph.scope, graph.project, mission_id=identity, goal=state, key=identity)
    start = datetime.fromtimestamp(time.time() - 10000, timezone.utc).isoformat()
    run = graph.put_node("Run", {"engine": "fixture", "started_at": start}, {"creator": "fixture"})
    graph.put_edge(identity, run.id, "executed_as")
    steps = (("APPROVED", "approve"), ("RUNNING", "launch"), ("VERIFYING", "verify_begin"),
             ("REVIEWING", "review_begin"), ("WAITING", "deliver_wait"))
    for version, (target, trigger) in enumerate(steps):
        command = WorkflowCommand if version == 0 else ObservedEvent
        store.apply(graph.scope, graph.project, command(mission_id=identity, to_state=target, trigger=trigger,
            expected_version=version, run_id=run.id), key=f"{identity}:{target}")
        if target == state:
            break
    if state == "APPROVED":
        graph.enter_queue(identity, start)
    return graph.require(identity)


def decision_cases(graph, now):
    def decision(**extra):
        return graph.put_node("Decision", {"title": "Fixture reminder", "options": ["acknowledge"], **extra}, {"creator": "fixture"})
    pending = decision()
    closed = decision()
    answer = graph.put_node("Answer", {"choice": "acknowledge"}, {"creator": "fixture"})
    graph.put_edge(answer.id, closed.id, "answers")
    replaced = decision()
    graph.put_edge(pending.id, replaced.id, "supersedes")
    decision(kind="ceiling_amendment")
    decision(options=[])
    decision(options={"approve": True})
    with patch("agentos.storage.graph.utc_now", return_value=datetime.fromtimestamp(now, timezone.utc).isoformat()):
        decision(title="Not yet overdue")
    store = WorkflowStore(graph.database)
    store.create(graph.scope, graph.project, mission_id="cancelled", goal="cancelled", key="cancelled")
    store.apply(graph.scope, graph.project, WorkflowCommand(mission_id="cancelled", to_state="CANCELLED",
        trigger="cancel", expected_version=0), key="cancelled:cancel")
    approval = decision(options=["approve", "reject"])
    graph.put_edge(approval.id, "cancelled", "decides")
    merged = decision(kind="auto_merge_blocked")
    graph.put_edge(merged.id, "watchdog-WAITING", "decides")
    row = graph.mission_rows(mission_id="watchdog-WAITING")[0]
    graph.put_node("Receipt", {"effect": "merge", "run": row["run_id"]}, {"creator": "fixture"})
    # More than one page of closed history must not hide the older open card.
    with graph.transaction() as tx:
        for index in range(1001):
            node = tx.put_node("Decision", {"title": str(index), "options": ["acknowledge"]}, {"creator": "fixture"})
            tx.put_edge(answer.id, node.id, "answers")
    return pending


def exercise(service, reading):
    import psycopg
    graph, now = service.graph, time.time() + 20000
    for state in ("APPROVED", "RUNNING", "VERIFYING", "REVIEWING", "WAITING"):
        mission(graph, state)
    decision = decision_cases(graph, now)
    rows, reminders = observations(service, now)
    assert len(rows) == 5 and [item["decision_id"] for item in reminders] == [decision.id]
    channel = Mock(channel_id="watchdog-fixture", background_delivery=False)
    channel.deliver_notification.return_value = {"ok": True}
    service.notifier = Notifier(graph, channels=[channel], now=lambda: now)
    service.open_decisions = Mock(side_effect=AssertionError("legacy card hydration forbidden"))
    service.remote_factory = Mock(side_effect=AssertionError("provider observation forbidden"))
    service.engine_capabilities = Mock(return_value={})
    with patch("agentos.service.refresh_stale_async") as refresh:
        rejected(psycopg.errors.InsufficientPrivilege, lambda: reading.watchdog(now=now))
        refresh.assert_not_called()
        with ThreadPoolExecutor(max_workers=3) as pool:
            list(pool.map(lambda _: service.watchdog(now=now), range(3)))
    receipts = [node for node in graph.nodes_of_type("Receipt", limit=1000) if node.payload.get("effect") == "state_notification"]
    assert {node.payload["state"] for node in receipts} == {"OVERDUE_APPROVED", "OVERDUE_RUNNING",
        "OVERDUE_VERIFYING", "OVERDUE_REVIEWING", "OVERDUE_WAITING", "DECISION_UNANSWERED"}
    assert len(receipts) == 6
    service.notifier.flush_due_digests(now + 1000)
    outcomes = [node for node in graph.nodes_of_type("Receipt", limit=1000) if node.payload.get("effect") == "notification_digest"]
    members = [member["member_id"] for node in outcomes for member in node.payload["members"]]
    assert len(members) == len(set(members)) == 6
    assert channel.deliver_notification.call_count == len(outcomes)
    service.remote_factory.assert_not_called()
    service.open_decisions.assert_not_called()
    return now, channel


def overflow_cases(service):
    graph, now = service.graph, time.time() + 20000
    wanted_decisions = set()
    with graph.transaction() as tx:
        for index in range(1001):
            wanted_decisions.add(tx.put_node("Decision", {"title": str(index), "options": ["acknowledge"]},
                                              {"creator": "fixture"}).id)
    collected = []
    for turn in range(4):
        _, reminders = observations(service, now + turn)
        assert len(reminders) <= 1000
        collected.extend(item["decision_id"] for item in reminders)
        reminders.finish()
        if not reminders.remaining:
            break
    else:
        raise AssertionError("reminder continuation did not finish")
    assert wanted_decisions <= set(collected) and len(collected) == len(set(collected))
    with graph.transaction() as tx:
        for index in range(1001):
            identity = f"overflow-{index}"
            tx.put_node("Mission", {"goal": identity}, {"creator": "fixture"}, node_id=identity)
            record_creation(tx.conn, tx.scope, tx.project, creation_body(tx.project, identity, identity,
                {"conversation_id": None, "decision_id": None}))
            tx.apply_workflow(WorkflowCommand(mission_id=identity, to_state="APPROVED", trigger="approve", expected_version=0))
    collected = []
    for turn in range(4):
        rows, _ = observations(service, now + turn)
        assert len(rows) <= 1000
        collected.extend(row["mission_id"] for row in rows)
        rows.finish()
        if not rows.remaining:
            break
    else:
        raise AssertionError("mission continuation did not finish")
    assert {f"overflow-{index}" for index in range(1001)} <= set(collected)
    assert len(collected) == len(set(collected))


def receipt_scope_cases(service, private, now):
    graph = service.graph
    run = graph.mission_rows(mission_id='watchdog-APPROVED')[0]['run_id']
    decision = graph.put_node('Decision', {'kind': 'auto_merge_blocked',
        'title': 'Scoped merge reminder', 'options': ['retry']}, {'creator': 'fixture'})
    graph.put_edge(decision.id, 'watchdog-APPROVED', 'decides')
    other = ProjectGraph(graph.database, graph.scope, private)
    # A readable foreign project can contain the same payload run reference;
    # it cannot close this project's owner card.
    other.put_node('Receipt', {'effect': 'merge', 'run': run}, {'creator': 'fixture'})
    graph.put_node('Receipt', {'effect': 'different_effect', 'run': run}, {'creator': 'fixture'})
    _, reminders = observations(service, now)
    assert decision.id in {row['decision_id'] for row in reminders}
    graph.put_node('Receipt', {'effect': 'merge', 'run': run}, {'creator': 'fixture'})
    _, reminders = observations(service, now)
    assert decision.id not in {row['decision_id'] for row in reminders}


def _timeout_ms(value):
    text = str(value).strip().lower()
    if text.endswith("ms"):
        return float(text[:-2])
    if text.endswith("min"):
        return float(text[:-3]) * 60000
    if text.endswith("s"):
        return float(text[:-1]) * 1000
    return float(text)


def integrity_observation_cases(graph, admin, database, scope, project):
    """A report-budget snapshot walk must not block an interactive read."""
    from agentos.storage import graph as graph_store
    from agentos.storage.database import require_project
    from agentos.storage.integrity import IntegrityReader, extend, verify

    obs = database.integrity_observations
    node = graph.put_node("Event", {"kind": "integrity-fixture"}, {"creator": "fixture"})
    with patch("agentos.storage.integrity.verify", wraps=verify) as full, \
            patch("agentos.storage.integrity.extend", wraps=extend) as incremental:
        graph._integrity.observe(obs)
        assert full.call_count == 1
        incremental.assert_not_called()
        appended = graph.put_node("Event", {"kind": "integrity-appended"}, {"creator": "fixture"})
        graph.put_edge(node.id, appended.id, "produced")
        other = IntegrityReader(ProjectGraph(database, scope, project))
        other.observe(obs)
        assert full.call_count == 1
        assert incremental.call_count == 1
        seen = obs.observed(scope.workspace, other.token())
        assert seen["healthy"] and not seen["stale"]
        assert seen["payload_chain"]["checked_count"] >= 2
        tampered = graph.put_node("Event", {"kind": "integrity-tampered"}, {"creator": "fixture"})
        kept = admin.execute(
            "SELECT payload FROM agentos.graph_nodes WHERE workspace_id=%s AND id=%s",
            (scope.workspace, tampered.id)).fetchone()[0]
        admin.execute(
            "UPDATE agentos.graph_nodes SET payload=%s WHERE workspace_id=%s AND id=%s",
            (b'{"kind":"altered"}', scope.workspace, tampered.id))
        try:
            other.observe(obs)
            broken = obs.observed(scope.workspace, other.token())
            assert not broken["healthy"]
            assert not broken["payload_chain"]["healthy"]
        finally:
            admin.execute(
                "UPDATE agentos.graph_nodes SET payload=%s WHERE workspace_id=%s AND id=%s",
                (kept, scope.workspace, tampered.id))

    graph.verify_integrity()
    obs._resume.clear()
    obs.next_at.clear()
    with patch("agentos.storage.integrity.verify", wraps=verify) as full, \
            patch("agentos.storage.integrity.extend", wraps=extend) as incremental:
        graph._integrity.observe(obs)
        assert full.call_count == 1
        incremental.assert_not_called()
        seeded = obs.reports[scope.workspace]
        resumes = {key: (entry.get("token"), entry.get("healthy"), id(entry.get("state")))
                   for key, entry in obs._resume.items()}

        class Rollback(Exception):
            pass

        try:
            with graph.transaction() as tx:
                tx.put_node("Event", {"kind": "uncommitted-observation"}, {"creator": "fixture"})
                graph._integrity.observe(obs)
                raise Rollback()
        except Rollback:
            pass
        assert obs.reports[scope.workspace] is seeded
        assert {key: (entry.get("token"), entry.get("healthy"), id(entry.get("state")))
                for key, entry in obs._resume.items()} == resumes
        kept_verified = admin.execute(
            "SELECT payload FROM agentos.graph_nodes WHERE workspace_id=%s AND id=%s",
            (scope.workspace, node.id)).fetchone()[0]
        admin.execute(
            "UPDATE agentos.graph_nodes SET payload=%s WHERE workspace_id=%s AND id=%s",
            (b'{"kind":"altered-verified"}', scope.workspace, node.id))
        try:
            explicit = graph.verify_integrity()
            assert not explicit["healthy"]
            published = obs.observed(scope.workspace, graph._integrity.token())
            assert not published["healthy"]
            graph.put_node("Event", {"kind": "integrity-after-corruption"}, {"creator": "fixture"})
            graph._integrity.observe(obs)
            incremental.assert_not_called()
            later = obs.observed(scope.workspace, graph._integrity.token())
            assert not later["healthy"]
        finally:
            admin.execute(
                "UPDATE agentos.graph_nodes SET payload=%s WHERE workspace_id=%s AND id=%s",
                (kept_verified, scope.workspace, node.id))

    graph.verify_integrity()
    obs._resume.clear()
    obs.next_at.clear()
    hold = {"cursor_held": False, "worker_outcome": None, "entered": Event(), "release": Event()}
    budgets = {}
    real = graph_store._audit_rows
    real_observe = IntegrityReader.observe

    def capturing_observe(reader, observer):
        try:
            result = real_observe(reader, observer)
        except Exception as exc:
            hold["worker_outcome"] = exc
            hold["cursor_held"] = False
            raise
        hold["worker_outcome"] = True
        return result

    def held(cursor, cancelled):
        conn = cursor.connection
        budgets["isolation"] = conn.execute("SHOW transaction_isolation").fetchone()["transaction_isolation"]
        budgets["timeout"] = conn.execute("SHOW statement_timeout").fetchone()["statement_timeout"]
        hold["cursor_held"] = True
        hold["entered"].set()
        try:
            if not hold["release"].wait(5):
                raise AssertionError("observation cursor was not released")
            yield from real(cursor, cancelled)
        finally:
            hold["cursor_held"] = False

    thread = None
    try:
        with patch.object(IntegrityReader, "observe", capturing_observe), \
                patch.object(graph_store, "_audit_rows", held):
            graph.schedule_integrity_observation()
            assert hold["entered"].wait(5), "observation did not open a cursor"
            report = graph.current_integrity()
            assert report["available"]
            interactive = {}
            with database.transaction(scope) as conn:
                interactive["timeout"] = conn.execute("SHOW statement_timeout").fetchone()["statement_timeout"]
                interactive["isolation"] = conn.execute("SHOW transaction_isolation").fetchone()["transaction_isolation"]
                require_project(conn, scope, project)
                assert conn.execute(
                    "SELECT id FROM graph_nodes WHERE workspace_id=%s LIMIT 1",
                    (scope.workspace,)).fetchone() is not None
            check_held_cursor_read(hold["cursor_held"], hold["worker_outcome"])
            hold["release"].set()
            thread = obs.thread
            if thread is not None:
                thread.join(5)
            check_observation_worker(hold["worker_outcome"], thread is not None and thread.is_alive())
    finally:
        hold["release"].set()
        thread = thread if thread is not None else obs.thread
        if thread is not None:
            thread.join(5)
    assert budgets["isolation"].lower() == "repeatable read"
    assert _timeout_ms(budgets["timeout"]) == 60000
    assert _timeout_ms(interactive["timeout"]) == 5000
    assert interactive["isolation"].lower() == "read committed"

    entered = Event()

    def waiting(cursor, cancelled):
        entered.set()
        deadline = time.monotonic() + 5
        while not cancelled():
            if time.monotonic() > deadline:
                raise AssertionError("observation was not cancelled")
            time.sleep(0.01)
        raise graph_store.StorageError("storage.integrity_observation_stopped")

    obs.next_at.clear()
    obs._resume.clear()
    with patch.object(graph_store, "_audit_rows", waiting):
        graph.schedule_integrity_observation()
        assert entered.wait(5)
        assert obs.connection is not None
        obs.close()
    assert obs.connection is None
    assert obs.closed
    thread = obs.thread
    if thread is not None:
        assert not thread.is_alive()


def prove(binaries):
    from psycopg.conninfo import make_conninfo
    with TemporaryDirectory(prefix="aos-watchdog-") as directory, native_fixture(binaries) as (dsn, admin):
        root = Path(directory)
        scope, reader, project, private = scoped_identity(admin, "watchdog")
        host = IdentityAdmin(admin).host(scope.workspace, "fixture")
        database = Database(make_conninfo(dsn, user="aos_runtime"))
        try:
            with mission_services(database, scope, reader, project, host, root) as (service, reading):
                now, channel = exercise(service, reading)
                receipt_scope_cases(service, private, now)
                sends = channel.deliver_notification.call_count
                blobs = BlobStore(root / "bodies")
                with restored_native_fixture(binaries, admin, scope.workspace, root, blobs, []) as (restored, _):
                    restored_db = Database(make_conninfo(restored.info.dsn, user="aos_runtime"))
                    try:
                        with mission_services(restored_db, scope, reader, project, host, root) as (fresh, _reading):
                            fresh.notifier = Notifier(fresh.graph, channels=[channel], now=lambda: now)
                            fresh.engine_capabilities = Mock(return_value={})
                            with patch("agentos.service.refresh_stale_async"):
                                fresh.watchdog(now=now)
                            assert fresh.notifier.flush_due_digests(now + 2000) == []
                            assert channel.deliver_notification.call_count == sends
                    finally:
                        restored_db.close()
                overflow_cases(service)
                integrity_observation_cases(service.graph, admin, database, scope, project)
                recovery.fence_project(database, scope, project, reason="fixture recovery")
                rejected(StorageError, lambda: observations(service, now))
            return {"public_watchdog_native_missions_and_reminders": True, "concurrent_warnings_deduplicated": True,
                    "closed_and_ineligible_history_filtered_before_cap": True, "active_collections_paged_with_durable_continuation": True,
                    "reader_and_stale_worker_denied": True, "cold_restore_no_duplicate_send": True,
                    "merge_receipts_scoped_by_project_and_effect": True,
                    "integrity_observation_does_not_block_interactive_reads": True,
                    "real_provider_calls": False, "production_connected": False}
        finally:
            database.close()


if __name__ == "__main__":
    proof_cli(prove, __doc__)
