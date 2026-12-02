"""Disposable PostgreSQL checks for the service's shared effect driver."""

from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest.mock import patch
from uuid import uuid4

from agentos.storage.database import StorageError
from agentos.storage.effect_queue import PostgresEffectQueue
from agentos.storage.graph import GraphStore
from agentos.storage.workflow import WorkflowStore
from agentos.workflow import ObservedEvent, WorkflowCommand, WorkflowError


def exercise(admin, database, scope, project, other, private):
    import psycopg
    from tools.postgres_core_proof import rejected

    workflow = WorkflowStore(database)
    calls, failures = [], []

    def transition(label):
        workflow.create(scope, project, mission_id=label, goal=label, key=label)
        workflow.apply(scope, project, WorkflowCommand(label, "APPROVED", "approve", expected_version=0), key=label + "-approve")
        workflow.apply(scope, project, ObservedEvent(label, "RUNNING", "launch", expected_version=1), key=label + "-run")
        return workflow.apply(scope, project, ObservedEvent(label, "FAILED", "provider_failed", expected_version=2), key=label + "-fail")

    def queue(callback=lambda effect, row, event: {}):
        return PostgresEffectQueue(
            database, scope, project, owner="fixture", execute_effect=callback,
            on_effect_delivered=lambda effect, row, result: calls.append(row["effect_id"]),
            on_effect_failed=lambda mission, row, receipt: failures.append(receipt),
            error_type=WorkflowError)

    def expire(row):
        from agentos.storage.effects import EffectStore
        from tests.support import wait_until
        effects = EffectStore(database)
        effects.renew(scope, project, row['id'], row['claim_token'], lease_seconds=1)
        assert wait_until(lambda: row['id'] in {item['id'] for item in effects.unresolved(scope, project)}, timeout=5)

    first, entered, finish = transition("worker-order"), Event(), Event()
    def blocked_callback(effect, row, event):
        entered.set()
        assert finish.wait(5), "fixture worker was not released"
        return {"ordinal": row["ordinal"]}

    driver = queue(blocked_callback)
    with ThreadPoolExecutor(max_workers=1) as workers:
        running = workers.submit(driver.drive, transition_event_id=first["event_id"], limit=1)
        try:
            assert entered.wait(5)
            assert queue().claim(transition_event_id=first["event_id"]) is None
            unrelated = transition("worker-unrelated")
            assert queue().drive(transition_event_id=unrelated["event_id"], limit=1)[0]["delivered"]
        finally:
            finish.set()
        assert running.result(timeout=5)[0]["delivered"]
    # A fresh worker resumes after the persisted receipt, preserving ordinal order.
    restarted = queue(lambda effect, row, event: {"ordinal": row["ordinal"]})
    delivered = restarted.drive(transition_event_id=first["event_id"])
    assert len(delivered) == len(first["effects"]) - 1 and all(row["delivered"] for row in delivered)
    assert restarted.drive(transition_event_id=first["event_id"]) == []
    with database.transaction(scope) as conn:
        receipts = conn.execute("SELECT receipt_id FROM effects WHERE mission_id='worker-order' ORDER BY ordinal").fetchall()
        for ordinal, row in enumerate(receipts):
            receipt = GraphStore(conn, scope, project).require(row["receipt_id"])
            assert receipt.payload["result"] == {"ordinal": ordinal}
            assert receipt.payload["transition_event"] == first["event_id"]

    second = transition("worker-renew")
    renewed = Event()
    heartbeat = queue(lambda *args: {"heartbeat": renewed.wait(3)})
    heartbeat._WORKFLOW_EFFECT_LEASE_SECONDS = 1
    original_renew = heartbeat.store.renew
    renewals = []
    def renew(*args, **kwargs):
        result = original_renew(*args, **kwargs)
        renewals.append(result)
        if len(renewals) > 1:
            renewed.set()
        return result
    with patch.object(heartbeat.store, "renew", side_effect=renew):
        assert heartbeat.drive(transition_event_id=second["event_id"], limit=1)[0]["delivered"]
    assert renewed.is_set()

    third = transition("worker-expired")
    stale = queue().claim(transition_event_id=third["event_id"])
    rejected(StorageError, lambda: driver.store.renew(scope, project, stale["id"], uuid4()))
    expire(stale)
    rejected(WorkflowError, lambda: driver.renew(stale))
    rejected(StorageError, lambda: driver.complete(stale, {}))
    assert driver.release(stale, RuntimeError()) is None
    assert driver.claim(transition_event_id=third["event_id"]) is None
    assert stale["id"] in {row["id"] for row in driver.store.unresolved(scope, project)}

    fourth = transition("worker-failed")
    def interrupt(*args):
        raise RuntimeError("a callback may have performed an external action")
    failure = queue(interrupt).drive(transition_event_id=fourth["event_id"])
    assert len(failure) == 1 and failure[0]["dead_lettered"] and not failure[0]["delivered"]
    assert failures[-1].payload["error"] == "RuntimeError"
    assert queue().drive(transition_event_id=fourth["event_id"]) == []

    fifth = transition("worker-receipt-crash")
    pending = queue().claim(transition_event_id=fifth["event_id"])
    with patch.object(GraphStore, "put_node", side_effect=RuntimeError("receipt unavailable")):
        rejected(RuntimeError, lambda: driver.complete(pending, {"external_action": "completed"}))
    with database.transaction(scope) as conn:
        row = conn.execute("SELECT state,receipt_id FROM effects WHERE id=%s", (pending["id"],)).fetchone()
        assert row == {"state": "claimed", "receipt_id": None}
    expire(pending)
    assert queue().drive(transition_event_id=fifth["event_id"]) == []

    sixth = transition("worker-intent")
    intent = queue().claim(transition_event_id=sixth["event_id"])
    intent["effect"] = "not-the-recorded-effect"
    rejected(WorkflowError, lambda: driver.execute(intent))
    rejected(psycopg.errors.InsufficientPrivilege, lambda: driver.store.claim(other, project))
    assert driver.graph.get("secret") is None
    with database.transaction(other) as conn:
        foreign_event = GraphStore(conn, other, private).put_node("Event", {"kind": "fixture"}, {"creator": "fixture"})
    assert driver.claim(transition_event_id=foreign_event.id) is None
    assert driver.graph.get(foreign_event.id) is None

    seventh = transition("worker-loses-lease-during-action")
    executed = []
    def expired_callback(effect, row, event):
        executed.append(row["effect_id"])
        expire(row)
        return {"external_action": "completed"}
    outcomes = queue(expired_callback).drive(transition_event_id=seventh["event_id"])
    assert len(executed) == len(outcomes) == 1 and not outcomes[0]["delivered"]
    assert queue(expired_callback).drive(transition_event_id=seventh["event_id"]) == []
    assert len(executed) == 1
    return ["shared_effect_driver_preserves_order_across_workers_and_restart",
            "shared_effect_driver_renews_with_database_time",
            "expired_effect_cannot_renew_deliver_or_release",
            "callback_failure_has_durable_receipt_and_blocks_successors",
            "receipt_failure_rolls_back_and_does_not_replay_external_action",
            "worker_checks_recorded_intent_and_project_access",
            "worker_losing_lease_during_action_cannot_record_success_or_repeat"]
