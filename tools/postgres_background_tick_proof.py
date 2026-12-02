"""Disposable proof that background ticks skip, not fail, on a busy commit-order lock.

For each background writer (workflow-effect claim, watchdog warnings, draft
aging reminders, engine-health alerts and planning-schema probe admission):

- with nothing due, the tick finishes at once while another connection holds
  the workspace commit-order lock (journal_heads FOR UPDATE);
- with work due and the lock free, it claims or records exactly as before;
- with work due and the lock held past the lock timeout, it returns without
  raising and records nothing, and the next tick does the work.
"""

from contextlib import contextmanager
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Event, Thread
import time
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentos.engine_health import record_planning_schema_event
from agentos.service import MissionService
from agentos.storage import planning_probes as probes
from agentos.storage.blobs import BlobStore
from agentos.storage.database import Database, commit_order_busy, require_project, skip_when_busy
from agentos.storage.effect_queue import PostgresEffectQueue
from agentos.storage.identity import IdentityAdmin
from agentos.storage.project_graph import ProjectGraph
from agentos.storage.service import PostgresServicePersistence
from agentos.storage.workflow import WorkflowStore
from agentos.workflow import ObservedEvent, WorkflowCommand, WorkflowError
from tools.postgres_core_proof import rejected
from tools.postgres_rehearsal import native_fixture, scoped_identity, proof_cli

PROMPT = 2.0
CAPABILITY = {"eligibility": {"selectable": True, "planning": False}}
NOW = 200000.0


@contextmanager
def held(graph):
    """Hold the workspace commit-order lock in another connection."""
    taken, release, failures = Event(), Event(), []

    def holder():
        try:
            with graph.database.transaction(graph.scope, budget="job") as conn:
                require_project(conn, graph.scope, graph.project, write=True)
                taken.set()
                release.wait(60)
        except Exception as exc:  # surfaced below
            failures.append(exc)
            taken.set()

    thread = Thread(target=holder, daemon=True)
    thread.start()
    assert taken.wait(10) and not failures, failures
    try:
        yield
    finally:
        release.set()
        thread.join(10)
    assert not failures, failures


def timed(work):
    started = time.monotonic()
    result = work()
    return result, time.monotonic() - started


def idle(graph, work):
    """(a) Nothing due: no writer lock is taken, so a held lock costs nothing."""
    with held(graph):
        result, seconds = timed(work)
    assert seconds < PROMPT, seconds
    return result


def busy(graph, work):
    """(c) Work due, lock held: the tick waits out the lock timeout and skips."""
    with held(graph):
        result, seconds = timed(work)
    assert seconds >= 3, seconds  # it did reach the writer lock and wait
    return result, round(seconds, 3)


def effect_cases(graph):
    scope, project, database = graph.scope, graph.project, graph.database
    workflow, delivered = WorkflowStore(database), []

    def transition(label):
        workflow.create(scope, project, mission_id=label, goal=label, key=label)
        workflow.apply(scope, project, WorkflowCommand(label, "APPROVED", "approve", expected_version=0), key=label + "-a")
        workflow.apply(scope, project, ObservedEvent(label, "RUNNING", "launch", expected_version=1), key=label + "-r")
        return workflow.apply(scope, project, ObservedEvent(label, "FAILED", "provider_failed", expected_version=2),
                              key=label + "-f")

    queue = PostgresEffectQueue(database, scope, project, owner="fixture",
        execute_effect=lambda effect, row, event: {"ordinal": row["ordinal"]},
        on_effect_delivered=lambda effect, row, result: delivered.append(row["effect_id"]),
        on_effect_failed=lambda mission, row, receipt: None, error_type=WorkflowError)
    assert idle(graph, lambda: queue.drive()) == []
    first = transition("tick-effects")
    outcomes = queue.drive()
    assert len(outcomes) == len(first["effects"]) and all(row["delivered"] for row in outcomes), outcomes
    assert idle(graph, lambda: queue.drive()) == []
    second = transition("tick-effects-busy")
    skipped, seconds = busy(graph, lambda: queue.drive())
    assert skipped == []
    with database.transaction(scope) as conn:
        states = {row["state"] for row in conn.execute(
            "SELECT state FROM effects WHERE mission_id='tick-effects-busy'").fetchall()}
    assert states == {"pending"}, states
    later = queue.drive()
    assert len(later) == len(second["effects"]) and all(row["delivered"] for row in later), later
    with patch.object(queue.store, "claim", side_effect=RuntimeError("fixture failure")):
        rejected(RuntimeError, lambda: queue.drive())
    return {"effects_delivered": len(delivered), "busy_skip_seconds": seconds}


def warning_count(graph, anchor_id):
    with graph.database.transaction(graph.scope) as conn:
        return conn.execute(
            "SELECT count(*) AS n FROM graph_nodes n JOIN graph_edges e ON e.workspace_id=n.workspace_id "
            "AND e.project_id=n.project_id AND e.src=n.id WHERE n.type='Receipt' AND e.dst=%s "
            "AND e.type='receipt_of' AND convert_from(n.payload,'UTF8')::jsonb->>'effect'='state_notification'",
            (anchor_id,)).fetchone()["n"]


def warning_cases(service):
    graph = service.graph
    channel = SimpleNamespace(channel_id="tick-fixture")

    def decision(label):
        return graph.put_node("Decision", {"title": label, "options": ["yes", "no"]}, {"creator": "fixture"})

    def warn(node):
        return service._warn_once(node, state="DECISION_UNANSWERED", transition=f"decision:{node.id}",
                                  event_class="decision_reminder", title="Decision awaiting", body=node.id)

    with patch.object(service.notifier, "_digest_channels", return_value=[channel]):
        first = decision("tick-warning")
        warn(first)
        assert warning_count(graph, first.id) == 1
        # Already sent: the repeat tick decides that from the snapshot.
        idle(graph, lambda: warn(first))
        assert warning_count(graph, first.id) == 1
        second = decision("tick-warning-busy")
        assert busy(graph, lambda: warn(second))[0] is None
        assert warning_count(graph, second.id) == 0
        warn(second)
        assert warning_count(graph, second.id) == 1
        third = decision("tick-warning-error")
        with patch("agentos.storage.notification_warnings.enqueue", side_effect=RuntimeError("fixture failure")):
            rejected(RuntimeError, lambda: warn(third))
        # The digest-size count runs after the commit, never under the
        # commit-order lock: under load it ran past the statement timeout
        # there and rolled the warning back (2026-11-25).
        from agentos.storage import notification_warnings
        counted, original = [], notification_warnings.pending

        def observed(tx, channel_id):
            counted.append(getattr(tx.conn, "_agentos_commit_order_hold", None))
            return original(tx, channel_id)

        fourth = decision("tick-warning-count")
        with patch.object(notification_warnings, "pending", observed):
            warn(fourth)
        assert counted and all(hold is None for hold in counted), counted
        assert warning_count(graph, fourth.id) == 1
    return {"warnings_recorded": 3}


def alert_cases(service):
    graph = service.graph

    def canary(engine, passed):
        return graph.put_node("Event", {"kind": "engine.canary", "engine": engine, "passed": passed,
            "failure_kind": "nonzero_exit", "error": "fixture unavailable"}, {"creator": "fixture"})

    def alerts(engine):
        with graph.database.transaction(graph.scope) as conn:
            return conn.execute("SELECT count(*) AS n FROM graph_nodes WHERE type='Event' "
                "AND convert_from(payload,'UTF8')::jsonb->>'kind'='engine.unhealthy' "
                "AND convert_from(payload,'UTF8')::jsonb->>'engine'=%s", (engine,)).fetchone()["n"]

    with patch.object(service.notifier, "notify") as delivered:
        for engine in ("claude", "codex"):
            canary(engine, True)
            canary(engine, False)
        episode = service._canary_alert_episode("claude")
        service._notify_engine_unhealthy("claude", *episode)
        assert alerts("claude") == 1 and delivered.call_count == 1
        # The alert exists: the repeat tick finds it without the writer lock.
        idle(graph, lambda: service._notify_engine_unhealthy("claude", *episode))
        assert alerts("claude") == 1 and delivered.call_count == 2
        assert delivered.call_args_list[0].args[0].id == delivered.call_args_list[1].args[0].id
        busy_episode = service._canary_alert_episode("codex")
        busy(graph, lambda: service._notify_engine_unhealthy("codex", *busy_episode))
        assert alerts("codex") == 0 and delivered.call_count == 2
        service._notify_engine_unhealthy("codex", *busy_episode)
        assert alerts("codex") == 1 and delivered.call_count == 3
        canary("claude", True)
        idle(graph, lambda: service._notify_engine_unhealthy("claude", *episode))
        assert delivered.call_count == 3
    return {"alerts_recorded": 2}


def probe_cases(persistence, service):
    graph = service.graph
    service.transports = {"codex": object(), "grok": object()}
    capabilities = {"codex": CAPABILITY, "grok": CAPABILITY}
    launched = []

    def schedule():
        with patch.object(probes, "Thread", lambda target, **kwargs: SimpleNamespace(
                start=lambda: launched.append(target))):
            return service._schedule_planning_schema_recovery(now=NOW, capabilities=capabilities)

    def running(engine):
        with graph.database.transaction(graph.scope) as conn:
            return conn.execute("SELECT count(*) AS n FROM job_current WHERE kind=%s AND meta->>'engine'=%s "
                                "AND status='running'", (probes.KIND, engine)).fetchone()["n"]

    assert idle(graph, schedule) == []
    for at in (100.0, 101.0):
        record_planning_schema_event(graph, "codex", passed=False, observed_at=at)
    assert schedule() == ["codex"] and running("codex") == 1 and len(launched) == 1
    assert idle(graph, schedule) == []  # the running probe needs disposition first
    for at in (100.0, 101.0):
        record_planning_schema_event(graph, "grok", passed=False, observed_at=at)
    assert busy(graph, schedule)[0] == [] and running("grok") == 0
    assert schedule() == ["grok"] and running("grok") == 1 and len(launched) == 2
    with patch.object(probes, "admit", side_effect=RuntimeError("fixture failure")):
        rejected(RuntimeError, schedule)
    return {"probes_admitted": 2}


def classification_cases():
    import psycopg
    plain = psycopg.errors.LockNotAvailable("fixture")
    assert not commit_order_busy(plain)
    rejected(psycopg.errors.LockNotAvailable, lambda: _raise_in_skip(plain))


def _raise_in_skip(exc):
    with skip_when_busy():
        raise exc


def prove(binaries):
    from psycopg.conninfo import make_conninfo

    with TemporaryDirectory(prefix="aos-background-tick-") as directory, native_fixture(binaries) as (dsn, admin):
        root = Path(directory)
        scope, _reader, project, _ = scoped_identity(admin, "background tick")
        host = IdentityAdmin(admin).host(scope.workspace, "fixture")
        database = Database(make_conninfo(dsn, user="aos_runtime"))
        try:
            graph = ProjectGraph(database, scope, project)
            persistence = PostgresServicePersistence(graph, host=host, notification_channels=[],
                                                     blobs=BlobStore(root / "bodies"))
            service = MissionService(graph, state_root=root, engines={}, oracle_transports={},
                                     persistence=persistence)
            service.engine_capabilities = Mock(return_value={})
            try:
                classification_cases()
                result = {**effect_cases(graph), **warning_cases(service), **alert_cases(service),
                          **probe_cases(persistence, service)}
            finally:
                service.notifier.close()
        finally:
            database.close()
    return {"schema": "agentos.background-tick-proof.v1", **result,
            "idle_ticks_lock_free": True, "busy_ticks_skip_without_raising": True,
            "other_errors_propagate": True, "providers_invoked": False, "production_connected": False}


if __name__ == "__main__":
    proof_cli(prove, __doc__)
