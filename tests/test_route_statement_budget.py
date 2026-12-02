"""SQL statements per call for each route the iPhone app refreshes.

The iPhone app refreshes decisions, missions, jobs, backlog, Brain status,
Brain thread and repositories together (apps/ios/AgentOS/Store/AppStore.swift
refreshAll), and the readiness route is polled on its own. Each of those GET
calls is served here over real HTTP from a disposable PostgreSQL 18 cluster
seeded at production shape: a few hundred missions, a few thousand nodes and
edges, and about 90 queued Ideas.

A statement is one round trip that executes SQL on the server, counted at the
psycopg boundary: every cursor execute (including DECLARE), every server
cursor FETCH, and every BEGIN, COMMIT and SAVEPOINT. That is what
pg_stat_statements counts in production. Statements from the request thread
and from any thread the request starts are counted, except the rate-limited
observation refreshes (PERIODIC_THREADS), which run at most once per
interval and are shown in a failure message but not budgeted.

Each route is measured once warm (after a first call) and right after one
graph write, because production writes several times a second, so a cache
keyed by the journal position is cold for most refreshes. A count above the
route's budget fails. Run this module directly to print the current counts:

  PYTHONPATH=. python3 tests/test_route_statement_budget.py --print
"""
from __future__ import annotations

from collections import Counter
from contextlib import ExitStack, contextmanager
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from unittest.mock import patch

from tests.native_case import NativeCase

AGENT = "/api/agent/v1"
TOKEN = "private-fixture-token-budget-owner"
MISSIONS = 300
QUEUED_IDEAS = 90
EVENTS_PER_MISSION = 6

#: Route -> statement budget per call. Set from the 2026-10-08 counts for the
#: routes no sweep builder is changing; backlog and missions carry the budget
#: a set-based read should meet, and are expected failures until it lands.
ROUTES = {
    "decisions": AGENT + "/decisions",
    "missions": AGENT + "/missions?projection=compact&limit=20",
    "jobs": AGENT + "/jobs",
    "backlog": AGENT + "/backlog",
    "brain_status": AGENT + "/brain/status",
    "brain_thread": AGENT + "/brain/thread",
    "repositories": AGENT + "/repos",
    "readiness": "/api/v1/readiness",
}
BUDGETS = {
    "decisions": 71,       # 2026-10-08: 1,905 before the open-Decision facts were read in sets
    # 2026-10-09: 95 after the page's per-row facts were read in sets; 2026-10-08: 474
    # (per-mission nested reads). Budget is the measured count plus a small margin.
    # Per-row limit: a failed-class row WITH a run adds the 3-statement live
    # process-registry liveness read (project access check, worker fence and
    # registry row) on top of the flat page count. It reads inside the page
    # snapshot as a nested savepoint; it stays per-row because batching it
    # needs a registry method that keeps the fence and reconciliation
    # refusals. MissionPageReadsNativeTest pins it.
    "missions": 103,
    "jobs": 51,
    "backlog": 74,         # 2026-10-08: 804 before eb0f98f4 bounded the eligibility reads
    # 2026-10-08: 2,913 before the open-Decision facts were read in sets; after, 145 on a
    # Mac and 154-160 on the Fly gate (timing-dependent writes during sense), so 200.
    "brain_status": 200,
    "brain_thread": 105,   # 2026-10-08: 168 before one status snapshot reused its goal reads
    "repositories": 56,
    # 49, then 53 once an empty engine cache reads one durable latest observation per engine (PR #1228).
    "readiness": 55,
}
#: Today's counts for the routes whose fix is pending: a required ceiling,
#: so they cannot get worse (or error) while their target budget fails.
#: Empty since the 2026-10-09 missions fix landed; a new pending fix records
#: its route's measured count here until the fix lands.
TODAY = {}
#: Routes whose set-based fix is in flight in another change of the
#: 2026-10-08 database-cost sweep. Their budget is the target, not today.
#: The change that lands the fix deletes its entries here and in TODAY.
#: Until then the budget test is an expected failure; an unexpected
#: success fails the run, so the budget becomes required when the fix lands.
PENDING_FIXES = {}


#: Rate-limited background refreshes. A request may start one, but at most
#: once per interval, not per call; their cost is watched by the daily
#: pg_stat_statements check (agentos/storage/db_cost.py), not this budget.
PERIODIC_THREADS = frozenset({"graph-integrity-observation", "scoreboard-observation", "work-observation",
                              "usage-observation", "database-performance"})


class StatementCounter:
    """Count server round trips per thread at the psycopg boundary."""

    def __init__(self):
        self.lock = threading.Lock()
        self.counts = Counter()
        self.shapes = Counter()
        self.active = False

    def clear(self):
        with self.lock:
            self.counts.clear()
            self.shapes.clear()

    def _record(self, statement):
        if self.active:
            if hasattr(statement, "as_string"):
                try:
                    statement = statement.as_string(None)
                except Exception:
                    statement = type(statement).__name__
            if not isinstance(statement, (bytes, str)):
                statement = getattr(statement, "query", None) or type(statement).__name__
            if isinstance(statement, bytes):
                statement = statement.decode("utf-8", "replace")
            with self.lock:
                self.counts[threading.current_thread().name] += 1
                self.shapes[" ".join(str(statement).split())[:90]] += 1

    @contextmanager
    def installed(self):
        from psycopg._connection_base import BaseConnection
        from psycopg._cursor_base import BaseCursor
        counter = self
        originals = {}

        def wrap(owner, name, position):
            original = getattr(owner, name)
            originals[(owner, name)] = original

            def counted(self, *args, **kwargs):
                counter._record(args[position] if len(args) > position else None)
                return original(self, *args, **kwargs)
            setattr(owner, name, counted)

        for owner, name, position in ((BaseConnection, "_exec_command", 0), (BaseCursor, "_execute_send", 0),
                                      (BaseCursor, "_send_query_prepared", 1)):
            wrap(owner, name, position)
        try:
            yield self
        finally:
            for (owner, name), original in originals.items():
                setattr(owner, name, original)


def _started_threads(before):
    """The request thread and anything it started; joined so late statements count."""
    return [thread for thread in threading.enumerate()
            if thread not in before and thread is not threading.current_thread()]


class Fixture:
    """The disposable service, its HTTP server and the production-shaped seed."""

    def __init__(self, dsn, admin):
        self.stack = ExitStack()
        self.dsn, self.admin = dsn, admin

    def __enter__(self):
        try:
            self._start()
        except BaseException:
            self.stack.close()
            raise
        return self

    def __exit__(self, *exc):
        self.stack.close()

    def _start(self):
        from psycopg.conninfo import make_conninfo
        from agentos.server import make_handler
        from agentos.service import MissionService
        from agentos.storage.bearer import CredentialAdmin, PostgresPrincipalStore
        from agentos.storage.blobs import BlobStore
        from agentos.storage.database import Database, Scope
        from agentos.storage.identity import IdentityAdmin
        from agentos.storage.project_graph import ProjectGraph
        from agentos.storage.replay import RequestReplay
        from agentos.storage.service import PostgresServicePersistence
        from agentos.storage.service_jobs import ServiceJobs
        from agentos.storage.workflow import WorkflowStore
        from tools.postgres_http_context_proof import inert_brain
        from tools.postgres_service_jobs_proof import seed

        root = Path(self.stack.enter_context(TemporaryDirectory(prefix="aos-route-budget-"))).resolve()
        self.repository = seed(root)
        catalog = IdentityAdmin(self.admin)
        workspace = catalog.workspace("Route budget fixture")
        person = catalog.person(workspace, "fixture owner")
        owner = catalog.principal(workspace, person, provider="legacy-agent-api", subject="budget-owner")
        self.project = catalog.project(workspace, "budget")
        host = catalog.host(workspace, "fixture host")
        catalog.membership(workspace, self.project, owner, "owner")
        catalog.bind_checkout(workspace, host, str(self.repository), self.project)
        issuer = CredentialAdmin(self.admin, workspace)
        issuer.enroll("budget-owner", TOKEN)
        issuer.set_owner("budget-owner", True)
        database = Database(make_conninfo(self.dsn, user="aos_runtime"), max_connections=4)
        self.stack.callback(database.close)
        self.scope = Scope(workspace, owner)
        self.graph = ProjectGraph(database, self.scope, self.project)
        self.graph.runtime_config = {"browser_login": "fixture-owner@example.invalid"}
        self.workflow = WorkflowStore(database)
        state = root / "state"
        state.mkdir()
        (state / "repositories.json").write_text(json.dumps({"version": 1, "repositories": {
            "fixture/budget": {"slug": "fixture/budget", "source": "github", "status": "linked",
                               "root": str(self.repository)}}}))
        self.service = MissionService(
            self.graph, state_root=state, oracle_transports={}, engines={},
            persistence=PostgresServicePersistence(self.graph, host=host, blobs=BlobStore(root / "blobs"),
                                                   notification_channels=[]))
        jobs = ServiceJobs(self.service)
        self.stack.callback(jobs.close)
        brain = inert_brain(self.service, jobs, self.repository)
        replay = RequestReplay(database, lambda subject: database.resolve_verified_identity(
            workspace, provider="legacy-agent-api", subject=subject))
        with patch("agentos.server._served_build", return_value={}):
            self.handler = make_handler(self.service, jobs, ts_identity="fixture-owner@example.invalid",
                                        principal_store=PostgresPrincipalStore(database, workspace),
                                        request_replay=replay, brain_runtime=brain)
        if hasattr(self.handler, "close_contexts"):
            self.stack.callback(self.handler.close_contexts)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), self.handler)
        thread = threading.Thread(target=self.server.serve_forever, name="budget-http", daemon=True)
        thread.start()
        self.stack.callback(thread.join)
        self.stack.callback(self.server.server_close)
        self.stack.callback(self.server.shutdown)
        self.seed()

    def seed(self):
        """Production shape: missions in mixed states, their runs and events, Decisions, queued Ideas."""
        from agentos.workflow import ObservedEvent, WorkflowCommand
        root = str(self.repository)
        creator = {"creator": "fixture"}
        for number in range(MISSIONS):
            mission_id = f"budget-mission-{number:03d}"
            self.workflow.create(self.scope, self.project, mission_id=mission_id, goal=f"Budget goal {number}",
                                 key=mission_id, mission_payload={"goal": f"Budget goal {number}",
                                                                  "repository": {"root": root}})
            steps = (() if number % 3 == 0 else (("APPROVED", "approve"),) if number % 3 == 1 else
                     (("APPROVED", "approve"), ("RUNNING", "launch"), ("VERIFYING", "verify_begin"),
                      ("REVIEWING", "review_begin"), ("FAILED", "overseer_blocked", "fixture review")))
            for version, step in enumerate(steps):
                request = WorkflowCommand if version == 0 else ObservedEvent
                self.workflow.apply(self.scope, self.project, request(
                    mission_id=mission_id, to_state=step[0], trigger=step[1], expected_version=version,
                    run_id=None, blocked=step[2] if len(step) > 2 else None), key=f"{mission_id}:{version}")
        with self.graph.transaction() as tx:
            for number in range(MISSIONS):
                mission_id = f"budget-mission-{number:03d}"
                run = tx.put_node("Run", {"engine": "codex", "mission_id": mission_id}, creator)
                tx.put_edge(mission_id, run.id, "executed_as")
                for index in range(EVENTS_PER_MISSION):
                    event = tx.put_node("Event", {"kind": "fixture.progress", "mission": mission_id,
                                                  "step": index}, creator)
                    tx.put_edge(run.id, event.id, "produced")
                    tx.put_edge(mission_id, event.id, "produced")
                if number % 15 == 0:
                    decision = tx.put_node("Decision", {"kind": "fixture_question", "mission_id": mission_id,
                                                        "title": f"Question {number}", "options": ["yes", "no"],
                                                        "why_now": "fixture"}, creator)
                    tx.put_edge(decision.id, mission_id, "decides")
            # The Idea payload IdeaQueue.queue writes; its prior-art lookup is
            # response-only and would only slow the seed.
            for number in range(QUEUED_IDEAS):
                tx.put_node("Idea", {"text": f"Budget idea {number}: make the fixture faster",
                                     "repository_root": root, "tags": [], "status": "queued"}, creator)

    def get(self, route):
        connection = HTTPConnection("127.0.0.1", self.server.server_port, timeout=60)
        try:
            headers = {"Authorization": "Bearer " + TOKEN}
            connection.request("GET", route, headers=headers)
            response = connection.getresponse()
            return response.status, response.read()
        finally:
            connection.close()

    def write(self):
        self.graph.put_node("Event", {"kind": "fixture.tick", "at": time.time()}, {"creator": "fixture"})

    @contextmanager
    def readiness_inputs(self):
        # Only build/policy/canary observations are fixture inputs, as in
        # tools/postgres_http_context_proof.py; storage health is real.
        with patch.dict(self.handler.route_deps.served_build, {"exact": True}), \
                patch("agentos.server.policy_identity", return_value={"status": "ready"}), \
                patch("agentos.server._canary_dependency", return_value={
                    "status": "not_configured", "healthy_execution_engines": 0, "engines": []}):
            yield

    def measure(self, counter, route):
        """Statements for one warm call made right after a graph write."""
        with self.readiness_inputs():
            status, body = self.get(route)
            if status not in (200, 503):
                raise AssertionError(f"{route} answered {status}: {body[:300]!r}")
            self.write()
            before = set(threading.enumerate())
            counter.clear()
            counter.active = True
            try:
                status, body = self.get(route)
                for thread in _started_threads(before):
                    thread.join(timeout=30)
            finally:
                counter.active = False
        if status not in (200, 503):
            raise AssertionError(f"{route} answered {status}: {body[:300]!r}")
        counted = sum(count for name, count in counter.counts.items() if name not in PERIODIC_THREADS)
        return counted, dict(counter.counts), counter.shapes.most_common(8)


class RouteStatementBudgetTest(NativeCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.counter_scope = ExitStack()
        try:
            cls.fixture = cls.counter_scope.enter_context(Fixture(cls.dsn, cls.admin))
            cls.counter = cls.counter_scope.enter_context(StatementCounter().installed())
        except BaseException:
            cls.counter_scope.close()
            super().tearDownClass()
            raise

    @classmethod
    def tearDownClass(cls):
        cls.counter_scope.close()
        super().tearDownClass()

    def setUp(self):
        """One shared seeded fixture; no per-test workspace is needed."""

    def check(self, name, budget=None):
        budget = BUDGETS[name] if budget is None else budget
        count, threads, shapes = self.fixture.measure(self.counter, ROUTES[name])
        self.assertLessEqual(count, budget,
                             f"{ROUTES[name]} ran {count} SQL statements per call (budget {budget}); "
                             f"by thread: {threads}; most frequent: {shapes}")


def _ceiling_test(name):
    def test(self):
        self.check(name, TODAY[name])
    test.__name__ = f"test_{name}_does_not_exceed_todays_count"
    test.__doc__ = f"{ROUTES[name]} stays within its 2026-10-08 count of {TODAY[name]} statements."
    return test


def _route_test(name):
    def test(self):
        self.check(name)
    test.__name__ = f"test_{name}_statement_budget"
    test.__doc__ = f"{ROUTES[name]} stays within {BUDGETS[name]} statements per call."
    if name in PENDING_FIXES:
        test = unittest.expectedFailure(test)
        test.__doc__ = f"{ROUTES[name]}: expected failure until {PENDING_FIXES[name]}."
    return test


for _name in ROUTES:
    setattr(RouteStatementBudgetTest, f"test_{_name}_statement_budget", _route_test(_name))
for _name in TODAY:
    setattr(RouteStatementBudgetTest, f"test_{_name}_does_not_exceed_todays_count", _ceiling_test(_name))


class DatabaseCostNativeTest(NativeCase):
    """The daily cost check on a real cluster without pg_stat_statements loaded."""

    def setUp(self):
        super().setUp()
        from types import SimpleNamespace
        directory = TemporaryDirectory(prefix="aos-db-cost-")
        self.addCleanup(directory.cleanup)
        self.state = Path(directory.name)
        self.service = SimpleNamespace(graph=self.graph, state_root=self.state, notifier=None)

    def test_a_missing_extension_is_reported_and_reads_nothing_else(self):
        from agentos.storage import db_cost
        with self.database.read_snapshot(self.scope) as conn:
            self.assertIsNone(db_cost.read_snapshot(conn))
        self.assertEqual(db_cost.daily_check(self.service, now=1_791_419_400.0)["status"], "unavailable")
        self.assertIsNone(db_cost.daily_check(self.service, now=1_791_419_400.0 + 3600))

    def test_an_extension_that_is_not_preloaded_degrades_without_raising(self):
        from agentos.storage import db_cost
        # CREATE EXTENSION succeeds without shared_preload_libraries; every
        # read then fails. The check must log, record the day and return.
        # SCHEMA public as in deploy_state: where the superuser has a schema of
        # its own name ("agentos" on a Fly worker), the extension lands there.
        self.admin.execute("CREATE EXTENSION IF NOT EXISTS pg_stat_statements SCHEMA public")
        self.addCleanup(self.admin.execute, "DROP EXTENSION IF EXISTS pg_stat_statements")
        with self.assertLogs("agentos.storage.db_cost", "WARNING"):
            result = db_cost.daily_check(self.service, now=1_791_419_400.0)
        self.assertEqual(result["status"], "degraded")
        self.assertIn("ObjectNotInPrerequisiteState", result["error"])
        self.assertEqual(json.loads((self.state / db_cost.STATE_FILENAME).read_text())["checked_day"], "2026-10-08")
        # The pooled connection is usable afterwards: the failed read rolled back.
        self.assertEqual(self.graph.put_node("Event", {"kind": "fixture.after"}, {"creator": "fixture"}).type, "Event")


def main():
    from tests.native_case import postgres_binaries
    from tools.postgres_rehearsal import native_fixture
    started = time.monotonic()
    with native_fixture(postgres_binaries()) as (dsn, admin), Fixture(dsn, admin) as fixture, \
            StatementCounter().installed() as counter:
        print(f"seeded in {time.monotonic() - started:.1f} s", file=sys.stderr)
        results = {}
        for name, route in ROUTES.items():
            started = time.monotonic()
            count, threads, shapes = fixture.measure(counter, route)
            results[name] = {"statements": count, "budget": BUDGETS[name], "seconds": round(time.monotonic() - started, 2),
                             "threads": threads, "most_frequent": shapes}
        print(json.dumps(results, indent=1))


if __name__ == "__main__":
    if "--print" in sys.argv:
        main()
    else:
        unittest.main()
