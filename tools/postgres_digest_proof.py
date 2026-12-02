"""Disposable native routine digest claims, mock sends, and cold recovery."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sys
import time
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch
from urllib.error import HTTPError

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentos.attention import Notifier
from agentos.notification_digest import prepare
from agentos.storage import notification_delivery as delivery, recovery
from agentos.storage.notification_pending import pending
from agentos.storage.database import Database, Scope, StorageError
from agentos.storage.graph import GraphStore
from agentos.storage.project_graph import ProjectGraph
from agentos.storage.blobs import BlobStore
from agentos.storage.identity import IdentityAdmin
from tools.postgres_core_proof import rejected
from tools.postgres_notification_proof import draft
from tools.postgres_rehearsal import native_fixture, scoped_identity, mission_services, restored_native_fixture, proof_cli


def queued(graph, member, *, channel="fixture", **extra):
    return graph.put_node("Receipt", {"effect": "state_notification", "channel": channel,
        "member_id": member, "mission": None, "state": None, "transition": member,
        "title": "Fixture", "body": "Fixture digest", "enqueued_at": 100.0, **extra}, {"creator": "fixture"})


def receipts(graph, effect):
    return [node for node in graph.nodes_of_type("Receipt", limit=1000) if node.payload.get("effect") == effect]


def pending_ids(graph, channel="fixture"):
    with graph.database.transaction(graph.scope) as conn:
        return [member["member_id"] for member in pending(GraphStore(conn, graph.scope, graph.project, project_only=True), channel)]


def selection(graph):
    queued(graph, "old-pending")
    queued(graph, "attempted")
    graph.put_node("Receipt", {"effect": "notification_digest_attempt", "channel": "fixture",
                               "members": ["attempted"]}, {"creator": "fixture"})
    queued(graph, "earlier", mission="same-mission", state="QUEUED")
    queued(graph, "latest", mission="same-mission", state="QUEUED")
    queued(graph, "missing-mission", mission="missing", state="FAILED")
    decision = graph.put_node("Decision", {"title": "Closed fixture"}, {"creator": "fixture"})
    queued(graph, "closed-decision", decision=decision.id)
    answer = graph.put_node("Answer", {"choice": "acknowledge"}, {"creator": "fixture"})
    graph.put_edge(answer.id, decision.id, "answers")
    queued(graph, "backed-off", channel="legacy")
    graph.put_node("Receipt", {"effect": "notification_digest_backoff", "channel": "legacy"}, {"creator": "fixture"})
    queued(graph, "backed-off", channel="legacy")
    queued(graph, "between-backoffs", channel="legacy")
    graph.put_node("Receipt", {"effect": "notification_digest_backoff", "channel": "legacy"}, {"creator": "fixture"})
    queued(graph, "new-after-backoff", channel="legacy")
    graph.put_node("Receipt", {"effect": "notification_digest_backoff", "channel": "different-channel"}, {"creator": "fixture"})
    with graph.transaction() as tx:
        for index in range(1001):
            tx.put_node("Receipt", {"effect": "unrelated", "index": index}, {"creator": "fixture"})
    assert pending_ids(graph) == ["old-pending", "latest"]
    assert pending_ids(graph, "legacy") == ["new-after-backoff"]
    graph.put_node("Receipt", {"effect": "notification_digest", "channel": "fixture",
                               "members": [{"member_id": "old-pending"}]}, {"creator": "fixture"})
    assert pending_ids(graph) == ["latest"]
    notifier = Notifier(graph, channels=[Mock(channel_id="fixture", background_delivery=False)])
    graph.put_node("Receipt", {"effect": "decision_push_scheduled", "channel": "fixture",
                               "decision": decision.id, "fire_at": 100.0}, {"creator": "fixture"})
    assert any(result.get("suppressed") and result["decision"] == decision.id
               for result in notifier.flush_due_digests(1000.0))
    with graph.transaction() as tx:
        for index in range(1001):
            queued(tx, str(index), channel="overflow")
    assert pending_ids(graph, "overflow") == [str(index) for index in range(1001)]


def exercise(service, reading, private):
    import psycopg
    graph = service.graph
    channel = Mock(channel_id="fixture", background_delivery=False)
    notifier = Notifier(graph, channels=[channel], now=lambda: 100.0)
    service.notifier = notifier
    mission, claim = draft(service, "digest-workflow")
    service._dispatch_effect_notify_terminal(claim, {"state": "DRAFT_READY", "prior_state": "REVIEWING"})
    assert notifier.flush_due_digests(100.0) == []
    channel.deliver_notification.assert_not_called()

    def send(payload):
        attempts = receipts(graph, "notification_digest_attempt")
        dispatches = receipts(graph, "notification_digest_dispatch")
        assert attempts[-1].payload["delivery_id"] == payload["delivery_id"]
        assert any(r.payload["attempt_receipt_id"] == attempts[-1].id for r in dispatches)
        return {"ok": True}
    channel.deliver_notification.side_effect = send
    with ThreadPoolExecutor(max_workers=3) as pool:
        result = list(pool.map(lambda _: notifier.flush_due_digests(1000.0), range(3)))
    assert sum(len(rows) for rows in result) == 1
    assert channel.deliver_notification.call_count == 1
    assert len(receipts(graph, "notification_digest")) == 1
    recorded = receipts(graph, "notification_digest")[0]
    duplicate_send = Mock()
    attempted = graph.require(recorded.payload["attempt_receipt_id"])
    rejected(StorageError, lambda: delivery.invoke(graph, attempted, duplicate_send))
    duplicate_send.assert_not_called()
    with ThreadPoolExecutor(max_workers=3) as pool:
        repeats = list(pool.map(lambda _: delivery.outcome(graph, {**recorded.payload, "ok": None}), range(3)))
    assert all(row.id == recorded.id and row.payload["ok"] is True for row in repeats)
    rejected(StorageError, lambda: delivery.outcome(graph, {**recorded.payload, "channel": "wrong"}))
    reading.notifier = Notifier(reading.graph, channels=[channel])
    rejected(psycopg.errors.InsufficientPrivilege, lambda: reading.notifier.flush_due_digests(1000.0))
    hidden = ProjectGraph(graph.database, graph.scope, private)
    queued(hidden, "private-only")
    assert pending_ids(graph) == [] and pending_ids(hidden) == ["private-only"]

    for label, error, answer in (("ambiguous", None, {"ok": None}),
            ("rate-limited", HTTPError("https://fixture.invalid", 429, "fixture", {"Retry-After": "60"}, None), None),
            ("interrupted", KeyboardInterrupt("fixture"), None)):
        queued(graph, label)
        channel.deliver_notification.side_effect = error
        channel.deliver_notification.return_value = answer
        if isinstance(error, KeyboardInterrupt):
            rejected(KeyboardInterrupt, lambda: notifier.flush_due_digests(1000.0))
        else:
            outcome = notifier.flush_due_digests(1000.0)[0]
            assert outcome["ok"] == (None if label == "ambiguous" else False)
        calls = channel.deliver_notification.call_count
        assert notifier.flush_due_digests(10000.0) == []
        assert channel.deliver_notification.call_count == calls
    assert any(r.payload.get("retry_after_observed") == "60" for r in receipts(graph, "notification_digest"))

    queued(graph, "background-success")
    channel.background_delivery = True
    channel.deliver_notification.side_effect = None
    channel.deliver_notification.return_value = {"ok": True}
    background = notifier.flush_due_digests(1000.0)[0]
    assert background["pending"] and notifier.close(timeout_seconds=5) == []
    assert any(r.payload.get("attempt_receipt_id") == background["attempt_receipt_id"]
               and r.payload["ok"] is True for r in receipts(graph, "notification_digest"))
    channel.background_delivery = False

    queued(graph, "rollback")
    before = graph.mutation_token()
    with patch.object(GraphStore, "put_node", side_effect=RuntimeError("fixture attempt failed")):
        rejected(RuntimeError, lambda: notifier.flush_due_digests(1000.0))
    assert graph.mutation_token() == before and pending_ids(graph) == ["rollback"]
    # Process loss after reservation creates no repeatable call right.
    reservation = delivery.reserve(notifier, channel, 1000.0, prepare)
    assert reservation is not None
    assert Notifier(graph, channels=[channel]).flush_due_digests(1000.0) == []
    assert not any(r.payload["attempt_receipt_id"] == reservation[0].id for r in receipts(graph, "notification_digest_dispatch"))

    queued(graph, "background-fenced")
    channel.background_delivery = True
    worker = Mock()
    with patch.object(notifier, "_worker", return_value=worker):
        assert notifier.flush_due_digests(1000.0)[0]["pending"]
    _, deliver, complete = worker.submit.call_args.args
    calls = channel.deliver_notification.call_count
    recovery.fence_project(graph.database, graph.scope, graph.project, reason="fixture recovery")
    rejected(StorageError, deliver)
    rejected(StorageError, lambda: complete(None, StorageError("storage.notification_worker_fenced")))
    rejected(StorageError, lambda: notifier.flush_due_digests(1000.0))
    rejected(StorageError, lambda: delivery.outcome(graph, dict(recorded.payload)))
    assert channel.deliver_notification.call_count == calls
    assert Notifier(graph, channels=[channel]).flush_due_digests(1000.0) == []
    return channel


def decision_cases(graph, reader_graph):
    import psycopg
    from agentos.storage.notification_decisions import attempt_count
    clock = [time.time()]
    apns = Mock(channel_id="apns", background_delivery=False)
    apns.deliver_notification.return_value = {"ok": True}
    notifier = Notifier(graph, channels=[apns], now=lambda: clock[0])
    def decision(title, kind="fixture"):
        return graph.put_node("Decision", {"title": title, "kind": kind}, {"creator": "fixture"})
    first = decision("Concurrent enqueue")
    denied = Notifier(reader_graph, channels=[apns])
    rejected(psycopg.errors.InsufficientPrivilege, lambda: denied.notify(first))
    before = graph.mutation_token()
    with patch.object(GraphStore, "put_edge", side_effect=RuntimeError("fixture schedule edge failed")):
        rejected(RuntimeError, lambda: notifier.notify(first))
    assert graph.mutation_token() == before
    with ThreadPoolExecutor(max_workers=3) as pool:
        list(pool.map(lambda _: notifier.notify(first), range(3)))
    schedules = receipts(graph, "decision_push_scheduled")
    assert len(schedules) == 1 and schedules[0].payload["tier"] == "NEEDS-YOU"
    assert schedules[0].payload["fire_at"] == clock[0] + notifier._hold_down_seconds("NEEDS-YOU")
    more = [decision(f"Budget {index}") for index in range(6)]
    with ThreadPoolExecutor(max_workers=3) as pool:
        list(pool.map(notifier.notify, more))
    assert len(receipts(graph, "decision_push_scheduled")) == 6
    assert len(receipts(graph, "state_notification")) == 1
    with graph.transaction() as tx:
        assert attempt_count(tx, "apns", clock[0], 3600) == 6
    clock[0] += 3601
    blocked = decision("Blocked after budget expiry", "pipeline_recovery")
    # The routing reads run in a snapshot, never under the commit-order
    # lock: there they took 0.4 s per Decision on the core (2026-11-25).
    from agentos.storage import notification_decisions
    routed = []

    def unlocked(read):
        def observed(tx, *args):
            routed.append(getattr(tx.conn, "_agentos_commit_order_hold", None))
            return read(tx, *args)
        return observed
    with patch.object(notification_decisions, "recent_ack", unlocked(notification_decisions.recent_ack)), \
            patch.object(notification_decisions, "attempt_count", unlocked(notification_decisions.attempt_count)):
        notifier.notify(blocked)
    assert len(routed) == 2 and all(hold is None for hold in routed), routed
    assert receipts(graph, "decision_push_scheduled")[0].payload["tier"] == "BLOCKED"
    acknowledged = decision("Already acknowledged")
    answer = graph.put_node("Answer", {"choice": "acknowledge"}, {"creator": "fixture"})
    graph.put_edge(answer.id, acknowledged.id, "answers")
    reraised = decision("Already acknowledged")
    notifier.notify(reraised)
    assert any(r.payload.get("decision") == reraised.id for r in receipts(graph, "state_notification"))
    apns.deliver.assert_not_called()
    apns.deliver_notification.assert_not_called()
    # APNs carries the routine digest too: FYI members retain normal count
    # flushing. These are mock provider calls through the public notify path.
    # The digest-size count runs after the commit, never under the
    # commit-order lock: under load it passed the statement timeout there
    # and rolled the queued decision back (2026-11-25).
    counted, original = [], notification_decisions.pending

    def observed(tx, channel_id):
        counted.append(getattr(tx.conn, "_agentos_commit_order_hold", None))
        return original(tx, channel_id)
    routine = Notifier(graph, channels=[apns], now=lambda: clock[0])
    with patch.object(notification_decisions, "pending", observed):
        for index in range(5):
            routine.notify(decision(f"Routine {index}", "queue_groom_retirement"))
    assert len(counted) == 5 and all(hold is None for hold in counted), counted
    assert apns.deliver_notification.call_count == 1
    assert all(r.payload["channel"] == "apns" for r in receipts(graph, "decision_push_scheduled"))
    recovery.fence_project(graph.database, graph.scope, graph.project, reason="fixture decision recovery")
    rejected(StorageError, lambda: notifier.notify(decision("Stale notifier")))


def project_fixture(admin, database, scope, label, reader=None):
    identity = IdentityAdmin(admin)
    project = identity.project(scope.workspace, label)
    identity.membership(scope.workspace, project, scope.principal, "owner")
    if reader:
        identity.membership(scope.workspace, project, reader, "reader")
    return ProjectGraph(database, scope, project)


def scheduled_cases(graph):
    channel = Mock(channel_id="apns", background_delivery=False)
    channel.deliver.return_value = {"ok": True}
    channel.deliver_notification.return_value = {"ok": None}
    notifier = Notifier(graph, channels=[channel], now=lambda: 100.0)
    def add(label, *, creator=None):
        payload = {"title": label, "options": ["approve"] if creator else ["acknowledge"]}
        decision = graph.put_node("Decision", payload, {"creator": "fixture"})
        if creator:
            idea = graph.put_node("Idea", {"statement": label}, {"creator": creator})
            mission = graph.put_node("Mission", {"goal": label, "idea_id": idea.id}, {"creator": "fixture"})
            graph.put_edge(decision.id, mission.id, "decides")
        notifier.notify(decision)
        return decision
    first, second = add("Approval one", creator="owner"), add("Approval two", creator="owner")
    single = add("Ordinary decision")
    closed = add("Answered during hold-down")
    answer = graph.put_node("Answer", {"choice": "acknowledge"}, {"creator": "fixture"})
    graph.put_edge(answer.id, closed.id, "answers")
    assert notifier.flush_due_digests(100.0) == []
    before = graph.mutation_token()
    with patch.object(GraphStore, "put_edge", side_effect=RuntimeError("fixture scheduled attempt edge failed")):
        rejected(RuntimeError, lambda: notifier.flush_due_digests(1000.0))
    assert graph.mutation_token() == before
    channel.deliver.assert_not_called()
    channel.deliver_notification.assert_not_called()
    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(lambda _: notifier.flush_due_digests(1000.0), range(3)))
    assert sum(len(rows) for rows in results) == 3  # one batch, one single, one suppression
    assert channel.deliver.call_count == 1 and channel.deliver.call_args.args[0].id == single.id
    assert channel.deliver_notification.call_count == 1
    batch = receipts(graph, "approval_batch")[0]
    assert batch.payload["ok"] is None and {entry["decision"] for entry in batch.payload["members"]} == {first.id, second.id}
    assert channel.deliver_notification.call_args.args[0]["controls"] == ["Review"]
    with ThreadPoolExecutor(max_workers=3) as pool:
        duplicates = list(pool.map(lambda _: delivery.outcome(graph, {**batch.payload, "ok": True}), range(3)))
    assert all(row.id == batch.id and row.payload["ok"] is None for row in duplicates)
    assert not any(r.payload.get("decision") == closed.id for r in receipts(graph, "notification_attempt"))
    assert notifier.flush_due_digests(10000.0) == []

    # A synchronous interruption consumes only its own attempt, leaving the
    # next schedule available for a later tick.
    interrupted, remaining = add("Interrupt first"), add("Still unattempted")
    channel.deliver.side_effect = KeyboardInterrupt("fixture single send")
    rejected(KeyboardInterrupt, lambda: notifier.flush_due_digests(1000.0))
    assert any(r.payload.get("decision") == interrupted.id for r in receipts(graph, "notification_attempt"))
    assert not any(r.payload.get("decision") == remaining.id for r in receipts(graph, "notification_attempt"))
    channel.deliver.side_effect = None
    notifier.flush_due_digests(1000.0)
    assert channel.deliver.call_args.args[0].id == remaining.id

    # Budget rollover makes a new single available without any send trial.
    notifier._now = lambda: 5000.0
    add("Delayed background decision")
    channel.background_delivery = True
    worker = Mock()
    with patch.object(notifier, "_worker", return_value=worker):
        assert notifier.flush_due_digests(6000.0)
    _, send, _ = worker.submit.call_args.args
    calls = channel.deliver.call_count
    recovery.fence_project(graph.database, graph.scope, graph.project, reason="fixture scheduled recovery")
    rejected(StorageError, send)
    assert channel.deliver.call_count == calls
    assert Notifier(graph, channels=[channel]).flush_due_digests(10000.0) == []
    return channel


def health_cases(service, reading):
    import psycopg
    graph = service.graph
    channel = Mock(channel_id="health-fixture", background_delivery=False)
    channel.deliver.return_value = {"ok": True}
    service.notifier = Notifier(graph, channels=[channel])
    def canary(engine, passed, error="fixture unavailable"):
        return graph.put_node("Event", {"kind": "engine.canary", "engine": engine, "passed": passed,
            "failure_kind": "nonzero_exit", "error": error}, {"creator": "fixture"})
    canary("claude", False)
    assert service._canary_alert_episode("claude") is None
    canary("claude", True)
    assert service._canary_alert_episode("claude") is None
    first = canary("claude", False)
    latest = canary("claude", False, "fixture current failure")
    episode = service._canary_alert_episode("claude")
    assert episode[0] == first.id and episode[1]["error"] == latest.payload["error"]
    with ThreadPoolExecutor(max_workers=3) as pool:
        list(pool.map(lambda _: service._notify_engine_unhealthy("claude", *episode), range(3)))
    assert channel.deliver.call_count == 1
    alert = channel.deliver.call_args.args[0]
    assert alert.payload["episode"] == first.id and "claude /login" in alert.payload["remediation"]
    reading.notifier = Notifier(reading.graph, channels=[channel])
    rejected(psycopg.errors.InsufficientPrivilege, lambda: reading.notifier.notify(alert))
    service.notifier = Notifier(graph, channels=[channel])
    service._notify_engine_unhealthy("claude", *episode)
    assert channel.deliver.call_count == 1
    canary("claude", True)
    service._notify_engine_unhealthy("claude", *episode)
    assert channel.deliver.call_count == 1
    canary("codex", False, "authentication failed token=fixture-private-token")
    service._notify_engine_unhealthy("codex", *service._canary_alert_episode("codex"))
    assert channel.deliver.call_count == 2
    assert "fixture-private-token" not in str(channel.deliver.call_args.args[0].payload)

    generic = graph.put_node("Event", {"kind": "fixture.immediate", "title": "Fixture"}, {"creator": "fixture"})
    before = graph.mutation_token()
    with patch.object(GraphStore, "put_edge", side_effect=RuntimeError("fixture generic edge failed")):
        rejected(RuntimeError, lambda: service.notifier.notify(generic))
    assert graph.mutation_token() == before and channel.deliver.call_count == 2
    service.notifier.notify(generic)
    assert channel.deliver.call_count == 3
    channel.background_delivery = True
    worker = Mock()
    delayed = graph.put_node("Event", {"kind": "fixture.delayed"}, {"creator": "fixture"})
    with patch.object(service.notifier, "_worker", return_value=worker):
        service.notifier.notify(delayed)
    _, send, _ = worker.submit.call_args.args
    recovery.fence_project(graph.database, graph.scope, graph.project, reason="fixture health recovery")
    rejected(StorageError, send)
    assert channel.deliver.call_count == 3
    fresh = Notifier(graph, channels=[channel])
    fresh.notify(delayed)
    assert channel.deliver.call_count == 3


def system_health_cases(service):
    import json
    from agentos.storage.system_health_cards import recent, retain
    from agentos.system_health import DEPLOY_GATE_RED, SystemHealthPager, deploy_gate_card
    graph = service.graph
    channel = Mock(channel_id="health-fixture", background_delivery=False)
    channel.deliver.return_value = {"ok": True}
    service.notifier = Notifier(graph, channels=[channel])
    from agentos.worker import write_heartbeat
    now = time.time()
    write_heartbeat(Path(service.state_root), canaries_ready=True, pid=1, now=now)
    attestation = Path(service.state_root) / "continuous-deploy.json"
    red = {"commit": "f" * 40, "detail": "fixture red", "failed_at": now - 60, "failed_modules": ["test_gate"]}
    attestation.write_text(json.dumps({"deployed_commit": "e" * 40, "failed_candidate": red}))
    facts = {"commit": red["commit"], "failed_at": red["failed_at"], "failed_modules": ["test_gate"],
             "wedged_modules": [], "detail": "fixture red", "flake_rerun": False}
    payload = deploy_gate_card(Path(service.state_root), red["commit"], facts)
    with ThreadPoolExecutor(max_workers=3) as pool:
        written = list(pool.map(lambda _: retain(graph, payload), range(3)))
    assert len({node.id for node in written}) == 1 and [node.id for node in recent(graph, DEPLOY_GATE_RED, 10)] == [written[0].id]
    pager = SystemHealthPager(service, started_at=now - 1000, interval=30)
    first = pager.sweep(now)
    assert first[DEPLOY_GATE_RED] == {"status": "paged", "decision": written[0].id, "episode": red["commit"], "withdrawn": 0}
    service.notifier.flush_due_digests(now + 1)
    assert pager.sweep(now + 30)[DEPLOY_GATE_RED]["decision"] == written[0].id
    service.notifier.flush_due_digests(now + 31)
    assert channel.deliver.call_count == 1 and channel.deliver.call_args.args[0].payload["kind"] == DEPLOY_GATE_RED
    attestation.write_text(json.dumps({"deployed_commit": red["commit"]}))
    assert pager.sweep(now + 60)[DEPLOY_GATE_RED] == {"status": "clear", "withdrawn": 1}
    answers = [node.payload["choice"] for _, node in graph.neighbors(written[0].id, edge_type="answers", direction="in")]
    assert answers == ["withdrawn"] and service.open_decisions() == []
    service.notifier.flush_due_digests(now + 61)
    assert channel.deliver.call_count == 1


def warning_cases(service, reading):
    import psycopg
    from datetime import datetime, timezone
    from agentos.storage.workflow import WorkflowStore
    from agentos.workflow import WorkflowCommand, ObservedEvent
    graph = service.graph
    channel = Mock(channel_id="warning-fixture", background_delivery=False)
    channel.deliver_notification.return_value = {"ok": True}
    service.notifier = Notifier(graph, channels=[channel], now=lambda: 100.0)
    reading.notifier = Notifier(reading.graph, channels=[channel])
    workflow = WorkflowStore(graph.database)
    workflow.create(graph.scope, graph.project, mission_id="warning-mission", goal="Fixture overdue", key="warning-mission")
    workflow.apply(graph.scope, graph.project, WorkflowCommand(mission_id="warning-mission", to_state="APPROVED",
        trigger="approve", expected_version=0), key="warning-approve")
    mission = graph.require("warning-mission")
    def warn(target, state, transition, event_class="mission_overdue", owner=service):
        owner._warn_once(target, state=state, transition=transition, event_class=event_class,
                         title="Fixture warning", body="Fixture remains pending")
    interval = graph.enter_queue(mission.id, datetime.now(timezone.utc).isoformat())
    rejected(psycopg.errors.InsufficientPrivilege, lambda: warn(mission, "OVERDUE_APPROVED", f"APPROVED:{interval}", owner=reading))
    with ThreadPoolExecutor(max_workers=3) as pool:
        list(pool.map(lambda _: warn(mission, "OVERDUE_APPROVED", f"APPROVED:{interval}"), range(3)))
    assert len(pending_ids(graph, "warning-fixture")) == 1
    graph.leave_queue(mission.id)
    assert pending_ids(graph, "warning-fixture") == []
    next_interval = graph.enter_queue(mission.id, datetime.now(timezone.utc).isoformat())
    warn(mission, "OVERDUE_APPROVED", f"APPROVED:{interval}")
    assert pending_ids(graph, "warning-fixture") == []
    warn(mission, "OVERDUE_APPROVED", f"APPROVED:{next_interval}")
    assert len(pending_ids(graph, "warning-fixture")) == 1
    run = graph.put_node("Run", {"engine": "fixture"}, {"creator": "fixture"})
    graph.put_edge(mission.id, run.id, "executed_as")
    for version, (state, trigger) in enumerate((("RUNNING", "launch"), ("VERIFYING", "verify_begin")), start=1):
        workflow.apply(graph.scope, graph.project, ObservedEvent(mission_id=mission.id, to_state=state,
            trigger=trigger, expected_version=version, run_id=run.id), key=f"warning:{state}")
        assert pending_ids(graph, "warning-fixture") == []
        warn(mission, f"OVERDUE_{state}", f"{state}:{run.id}")
        assert len(pending_ids(graph, "warning-fixture")) == 1
    decision = graph.put_node("Decision", {"title": "Fixture reminder", "options": ["acknowledge"]}, {"creator": "fixture"})
    warn(decision, "DECISION_UNANSWERED", f"decision:{decision.id}", "decision_reminder")
    assert len(pending_ids(graph, "warning-fixture")) == 2
    answer = graph.put_node("Answer", {"choice": "acknowledge"}, {"creator": "fixture"})
    graph.put_edge(answer.id, decision.id, "answers")
    assert len(pending_ids(graph, "warning-fixture")) == 1
    assert service.notifier.flush_due_digests(1000.0)[0]["member_count"] == 1
    assert channel.deliver_notification.call_count == 1
    assert service.notifier.flush_due_digests(2000.0) == []
    recovery.fence_project(graph.database, graph.scope, graph.project, reason="fixture warning recovery")
    rejected(StorageError, lambda: warn(mission, "OVERDUE_VERIFYING", f"VERIFYING:{run.id}"))


def selection_races(graph):
    from agentos.storage import notification_schedules
    channel = Mock(channel_id='fixture', background_delivery=False)
    notifier = Notifier(graph, channels=[channel], now=lambda: 100.0)
    queued(graph, 'race-pending')

    def changed(selector):
        def select(tx, *args):
            locked = tx.conn.execute("SELECT 1 FROM pg_locks WHERE pid=pg_backend_pid() "
                "AND relation='agentos.journal_heads'::regclass AND mode='RowShareLock' AND granted").fetchone()
            assert locked is None, 'candidate selection held the workspace writer lock'
            result = selector(tx, *args)
            with ThreadPoolExecutor(max_workers=1) as executor:
                executor.submit(graph.put_node, 'Event', {'kind': 'fixture.race'}, {'creator': 'fixture'}).result(5)
            return result
        return select

    with patch.object(delivery, 'pending', changed(delivery.pending)):
        assert delivery.reserve(notifier, channel, 1000.0, prepare) is None
    assert not receipts(graph, 'notification_digest_attempt')
    assert delivery.reserve(notifier, channel, 1000.0, prepare) is not None

    decision = graph.put_node('Decision', {'title': 'Race decision', 'options': ['acknowledge']}, {'creator': 'fixture'})
    graph.put_node('Receipt', {'effect': 'decision_push_scheduled', 'channel': 'fixture',
        'decision': decision.id, 'fire_at': 200.0}, {'creator': 'fixture'})
    with patch.object(notification_schedules, 'scheduled', changed(notification_schedules.scheduled)):
        assert notification_schedules.reserve(notifier, 1000.0) == ([], [])
    assert not receipts(graph, 'notification_attempt')
    jobs, _ = notification_schedules.reserve(notifier, 1000.0)
    assert len(jobs) == 1
    channel.deliver.assert_not_called()
    channel.deliver_notification.assert_not_called()


def prove(binaries):
    from psycopg.conninfo import make_conninfo
    with TemporaryDirectory(prefix="aos-digest-") as directory, native_fixture(binaries) as (dsn, admin):
        root = Path(directory)
        scope, reader, project, private = scoped_identity(admin, "routine digest")
        database = Database(make_conninfo(dsn, user="aos_runtime"))
        host = IdentityAdmin(admin).host(scope.workspace, "fixture")
        try:
            with mission_services(database, scope, reader, project, host, root) as (service, reading):
                channel = exercise(service, reading, private)
                health_cases(service, reading)
                system_health_cases(service)
                warning_cases(service, reading)
                selection(project_fixture(admin, database, scope, "selection fixture"))
                selection_races(project_fixture(admin, database, scope, 'selection race fixture'))
                decisions = project_fixture(admin, database, scope, "decision fixture", reader)
                decision_cases(decisions, ProjectGraph(database, Scope(scope.workspace, reader), decisions.project))
                schedules = project_fixture(admin, database, scope, "scheduled fixture")
                scheduled_channel = scheduled_cases(schedules)
                blobs = BlobStore(root / "blobs")
                with restored_native_fixture(binaries, admin, scope.workspace, root, blobs, []) as (restored, _):
                    restored_db = Database(make_conninfo(restored.info.dsn, user="aos_runtime"))
                    try:
                        calls = channel.deliver_notification.call_count
                        graph = ProjectGraph(restored_db, scope, project)
                        assert Notifier(graph, channels=[channel]).flush_due_digests(10000.0) == []
                        assert channel.deliver_notification.call_count == calls
                        restored_schedules = ProjectGraph(restored_db, scope, schedules.project)
                        assert Notifier(restored_schedules, channels=[scheduled_channel]).flush_due_digests(10000.0) == []
                    finally:
                        restored_db.close()
            return {"atomic_concurrent_digest": True, "attempt_and_dispatch_before_mock_io": True,
                    "outcomes_atomic_and_bound": True, "ambiguous_429_interrupt_never_retried": True,
                    "reader_denial_project_isolation_rollback": True, "recovery_fences_delayed_send": True,
                    "legacy_selection_and_complete_paged_collection": True, "cold_restore_no_replay": True,
                    "decision_enqueue_atomic_budget_hold_down_and_ack_routing": True,
                    "scheduled_single_batch_suppression_interrupt_and_fencing": True,
                    "native_health_episode_and_generic_notifications": True,
                    "warnings_bound_to_current_interval_run_and_open_decision": True,
                    "real_provider_calls": False, "production_connected": False}
        finally:
            database.close()


if __name__ == "__main__":
    proof_cli(prove, __doc__)
