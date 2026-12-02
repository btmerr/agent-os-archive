"""Disposable proof that statement budgets by caller class survive a held writer lock.

One thread holds the workspace commit-order lock (journal_heads FOR UPDATE)
for eight seconds, a worst case for the queue of short background writers. Meanwhile a snapshot
read, the read-only delivery tick, the readiness reads, the Brain's board
projection, a job-class transaction and a real planning job run in other
threads. The reads and the tick complete at once, the job-class writers wait
and complete, and nothing raises QueryCanceled. An interactive writer queues
for the commit-order row up to database.budget.commit_order_lock_ms (15 s in
production, so short background writers no longer fail at their class bound);
the proof pins that budget to five seconds so the still-held lock surfaces as
LockNotAvailable inside the eight-second hold, which callers handle.
"""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Event
import time
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentos.runner.deliver import PullRequestRecord
from agentos.storage.blobs import BlobStore
from agentos.storage.database import Database, require_project
from agentos.storage.deferrals import pending_reconciliation
from agentos.storage.delivery_recovery_cards import offer
from agentos.storage.identity import IdentityAdmin
from agentos.storage.jobs import JobStore
from agentos.storage.planning_worker import PlanningWorker
from agentos.storage.runtime_health import dispatchability, state
from agentos.storage.watchdog import observations
from agentos.storage.workflow import WorkflowStore
from agentos.workflow import WorkflowCommand, ObservedEvent
from tools.postgres_rehearsal import native_fixture, scoped_identity, mission_services, proof_cli

HOLD_SECONDS = 8
# The interactive writer's commit-order wait, pinned below HOLD_SECONDS so the
# proof observes the bounded give-up rather than waiting out the production budget.
COMMIT_ORDER_WAIT_MS = 5000


def draft(graph, root, label):
    """A DRAFT_READY mission with its reviewed run and pull request."""
    store = WorkflowStore(graph.database)
    repository = {"root": str(root), "slug": "fixture/repo", "base_commit": "a" * 40}
    store.create(graph.scope, graph.project, mission_id=label, goal=label, key=label,
                 mission_payload={"goal": label, "repository": repository})
    allocation = {"run_id": label + ":run", "repository_root": str(root), "base_commit": "a" * 40,
                  "branch_name": "fixture/" + label, "worktree_path": str(root / "absent" / label),
                  "created_at": "2026-09-16T00:00:00Z"}
    run = graph.put_node("Run", {"allocation": allocation}, {"creator": "fixture", "mission": label},
                         node_id=label + ":run")
    graph.put_edge(label, run.id, "executed_as")
    record = PullRequestRecord(number=1, url="https://github.com/fixture/repo/pull/1", repository="fixture/repo",
                               base_branch="main", head_branch="fixture/" + label, head_commit="b" * 40, is_draft=True)
    bound = {key: getattr(record, key) for key in ("number", "url", "repository", "head_branch", "head_commit")}
    pr = graph.put_node("PullRequest", bound, {"creator": "fixture"})
    graph.put_edge(run.id, pr.id, "delivered_as")
    walk = (("APPROVED", "approve"), ("RUNNING", "launch"), ("VERIFYING", "verify_begin"),
            ("REVIEWING", "review_begin"), ("DRAFT_READY", "delivered"))
    for version, (target, trigger) in enumerate(walk):
        step = (WorkflowCommand if version == 0 else ObservedEvent)(
            mission_id=label, to_state=target, trigger=trigger, expected_version=version, run_id=run.id)
        store.apply(graph.scope, graph.project, step, key=f"{label}:{version}")
    review = graph.put_node("Review", {"approve": True, "head_commit": record.head_commit}, {"creator": "fixture"})
    graph.put_edge(run.id, review.id, "reviewed_by")
    return run, record


def timed(work):
    started = time.monotonic()
    result = work()
    return result, round(time.monotonic() - started, 3)


def prove(binaries):
    import psycopg
    from psycopg.conninfo import make_conninfo

    with TemporaryDirectory(prefix="aos-lock-contention-") as directory, native_fixture(binaries) as (dsn, admin):
        root = Path(directory)
        scope, reader, project, _ = scoped_identity(admin, "lock contention")
        host = IdentityAdmin(admin).host(scope.workspace, "fixture")
        database = Database(make_conninfo(dsn, user="aos_runtime"))
        try:
            with mission_services(database, scope, reader, project, host, root) as (service, _reading):
                return exercise(service, root, psycopg)
        finally:
            database.close()


def exercise(service, root, psycopg):
    from psycopg.errors import LockNotAvailable, QueryCanceled

    graph = service.graph
    scope, project = graph.scope, graph.project
    run, record = draft(graph, root, "contended")
    card, created = offer(graph, "contended", run.id, record, mode="merge", live={"state": "OPEN"})
    assert created
    blobs = BlobStore(root / "bodies")
    jobs = JobStore(graph.database, blobs)
    jobs.accept(scope, project, job_id="contended-job", kind="fixture", request={})
    claimed = jobs.claim(scope, project, "contended-job", expected_version=0)
    written = []

    def handler(bound, request, job_id, stream):
        event = bound.put_node("Event", {"kind": "lock-contention-fixture"}, {"creator": "fixture"})
        written.append(event.id)
        return {"event_id": event.id}

    worker = PlanningWorker(graph.database, blobs, scope, project, handlers={"fixture": handler},
                            stream_root=root / "worker-streams")
    held, release = Event(), Event()

    def holder():
        with graph.database.transaction(scope) as conn:
            require_project(conn, scope, project, write=True)
            held.set()
            assert release.wait(HOLD_SECONDS + 20)

    def snapshot_read():
        with graph.database.read_snapshot(scope) as conn:
            require_project(conn, scope, project)
            return conn.execute("SELECT count(*) AS n FROM graph_nodes WHERE workspace_id=%s AND project_id=%s",
                                (scope.workspace, project)).fetchone()["n"]

    now = time.time()

    def delivery_tick():
        rows, reminders = observations(service, now)
        holds = pending_reconciliation(graph, int(now))
        prior, created = offer(graph, "contended", run.id, record, mode="merge", live={"state": "OPEN"})
        assert prior.id == card.id and not created
        return {"missions": len(rows), "reminders": len(reminders), "holds": len(holds)}

    def readiness():
        status, _actual, _expected = state(graph)
        return {"state": status, **dispatchability(graph)}

    def board():
        return len(service.operator_board(repo_root=str(root))["missions"])

    def job_writer():
        with graph.database.transaction(scope, budget="job") as conn:
            require_project(conn, scope, project, write=True)
            return conn.execute("SELECT position FROM journal_heads WHERE workspace_id=%s",
                                (scope.workspace,)).fetchone()["position"]

    import agentos.policy as policy_mod
    real_get_int = policy_mod.get_int

    def pinned_get_int(key):
        if key == "database.budget.commit_order_lock_ms":
            return COMMIT_ORDER_WAIT_MS
        return real_get_int(key)

    def interactive_writer():
        try:
            with mock.patch.object(policy_mod, "get_int", side_effect=pinned_get_int):
                with graph.database.transaction(scope) as conn:
                    require_project(conn, scope, project, write=True)
        except LockNotAvailable:
            return "lock_not_available"
        raise AssertionError("an interactive writer acquired the held lock")

    with ThreadPoolExecutor(max_workers=8) as pool:
        holding = pool.submit(holder)
        assert held.wait(10), "the writer lock was not taken"
        acquired = time.monotonic()
        try:
            job = pool.submit(timed, job_writer)
            planning = pool.submit(timed, lambda: worker.run_claimed("contended-job", claimed))
            interactive = pool.submit(timed, interactive_writer)
            read, read_seconds = timed(snapshot_read)
            tick, tick_seconds = timed(delivery_tick)
            ready, ready_seconds = timed(readiness)
            missions, board_seconds = timed(board)
            contention, contention_seconds = interactive.result(timeout=30)
            waited_before_release = time.monotonic() - acquired
            remaining = HOLD_SECONDS - waited_before_release
            if remaining > 0:
                time.sleep(remaining)
        finally:
            release.set()
        holding.result(timeout=30)
        position, job_seconds = job.result(timeout=60)
        result, planning_seconds = planning.result(timeout=60)

    assert read > 0 and read_seconds < 3, (read, read_seconds)
    assert tick == {"missions": 0, "reminders": 0, "holds": 0} and tick_seconds < 3, (tick, tick_seconds)
    assert ready["state"] == "ready" and ready["missions_dispatchable"] and ready_seconds < 3, (ready, ready_seconds)
    # The board must answer while the lock is held. Its count depends on whether the
    # fixture's ready mission matches the board's repository root: macOS aliases the
    # temp directory (/var -> /private/var) and finds 0, Linux finds the 1 (Fly, 2026-10-10).
    assert missions in (0, 1) and board_seconds < 3, (missions, board_seconds)
    assert contention == "lock_not_available" and 4 <= contention_seconds < HOLD_SECONDS, contention_seconds
    assert HOLD_SECONDS - 1 <= job_seconds < HOLD_SECONDS + 5, job_seconds
    assert HOLD_SECONDS - 1 <= planning_seconds < HOLD_SECONDS + 5, planning_seconds
    assert result == {"event_id": written[0]} and graph.require(written[0]).type == "Event"
    finished = jobs.get(scope, project, "contended-job")
    assert finished["status"] == "done" and finished["attempts"][0]["error_code"] is None, finished
    assert isinstance(position, int)
    assert not any(isinstance(error, QueryCanceled) for error in (job.exception(), planning.exception()))
    return {"schema": "agentos.lock-contention-proof.v1", "held_seconds": HOLD_SECONDS,
            "snapshot_read_seconds": read_seconds, "delivery_tick_seconds": tick_seconds,
            "readiness_seconds": ready_seconds, "board_projection_seconds": board_seconds,
            "interactive_writer": contention, "interactive_writer_seconds": contention_seconds,
            "job_transaction_seconds": job_seconds, "planning_job_seconds": planning_seconds,
            "reads_and_tick_complete_under_held_lock": True, "job_class_waits_and_completes": True,
            "query_canceled_raised": False, "providers_invoked": False, "production_connected": False}


if __name__ == "__main__":
    proof_cli(prove, __doc__)
