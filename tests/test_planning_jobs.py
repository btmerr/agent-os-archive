"""Durable planning queue lifecycle without an HTTP listener."""

import contextlib
import json
import os
import tempfile
import sqlite3
import time
import unittest
from datetime import datetime
from types import SimpleNamespace
from unittest import mock
from pathlib import Path

from agentos import policy as policy_api
from agentos.oracle.jobs import Jobs
from agentos.oracle.planner import Planner, TURN_SCHEMA
from agentos.oracle.transport import KimiOracleTransport, OracleError, OracleTurn
from agentos.service import ServiceError
from tests.factories import NativeGraphCase
from tests.native_case import refuse_sqlite_graph
from tests.support import git, wait_until


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


class _NativeRetryFixture:
    """Exercise native retry SQL and projections without a PostgreSQL socket."""

    def __enter__(self):
        from agentos.storage.jobs import JobStore
        from agentos.storage.job_views import JobViews
        from agentos.storage.project_graph import ProjectGraph
        from agentos.storage.service_jobs import ServiceJobs

        self.stack = contextlib.ExitStack()
        self.db = sqlite3.connect(':memory:')
        self.stack.callback(self.db.close)
        self.db.row_factory = self._row
        self.db.create_function('to_timestamp', 1, lambda value: datetime.fromtimestamp(value).isoformat(' '))
        self.db.create_function('convert_from', 2, lambda value, encoding: bytes(value).decode(encoding))
        self.db.create_function('clock_timestamp', 0, lambda: datetime.now().isoformat(' '))
        self.db.executescript('''
            CREATE TABLE jobs(workspace_id TEXT, project_id TEXT, id TEXT PRIMARY KEY, kind TEXT,
                version INTEGER, current_attempt INTEGER, claim_token TEXT, lease_until TEXT,
                result_ref TEXT, request_ref TEXT, meta TEXT, accepted_at TEXT, dismissed_at TEXT,
                association_type TEXT, association_id TEXT, refresh_from_commit TEXT, refresh_to_commit TEXT,
                source_position INTEGER);
            CREATE TABLE job_attempts(workspace_id TEXT, project_id TEXT, job_id TEXT, attempt INTEGER,
                status TEXT, started_at TEXT, finished_at TEXT, error_code TEXT, error_ref TEXT, result_ref TEXT,
                retry_kind TEXT, retry_reason TEXT, reasoning_effort TEXT, stream_ref TEXT,
                PRIMARY KEY(workspace_id,job_id,attempt));
            CREATE VIEW job_current AS SELECT j.*,a.status FROM jobs j JOIN job_attempts a
                ON a.workspace_id=j.workspace_id AND a.job_id=j.id AND a.attempt=j.current_attempt;
            CREATE TABLE journal(workspace_id TEXT, project_id TEXT, stream TEXT, version INTEGER,
                kind TEXT, body BLOB);
            CREATE TABLE job_recoveries(workspace_id TEXT, project_id TEXT, job_id TEXT, attempt INTEGER,
                retry_class TEXT, trigger_ref TEXT, reserved_at TEXT, source_position INTEGER);
        ''')
        now = datetime.now().isoformat(' ')
        self.db.execute("INSERT INTO jobs(workspace_id,project_id,id,kind,version,current_attempt,request_ref,meta,accepted_at) "
                        "VALUES('workspace','project','job','new_idea',7,1,'{}','{}',?)", (now,))
        self.db.execute("INSERT INTO job_attempts(workspace_id,project_id,job_id,attempt,status,finished_at,error_code) "
                        "VALUES('workspace','project','job',1,'error',?,'oracle.transport_unavailable')", (now,))
        self.db.commit()
        graph = mock.Mock(spec=ProjectGraph)
        graph.scope = SimpleNamespace(workspace='workspace', principal='acting-principal')
        graph.project, graph.database = 'project', self
        self.cache_identity = 'retry-fixture'
        blobs = SimpleNamespace(read_json=lambda value: value)
        self.jobs = ServiceJobs.__new__(ServiceJobs)
        self.jobs.graph, self.jobs.blobs = graph, blobs
        self.jobs.store, self.jobs.views = JobStore(self, blobs), JobViews(graph, blobs)
        for target in ('agentos.storage.database.require_project', 'agentos.storage.jobs.require_project',
                       'agentos.storage.job_views.require_project', 'agentos.storage.service_jobs.retry_allowed'):
            self.stack.enter_context(mock.patch(target))
        self.stack.enter_context(mock.patch('agentos.storage.job_history.append', side_effect=self._append))
        return self

    def __exit__(self, *exc):
        return self.stack.__exit__(*exc)

    @staticmethod
    def _row(cursor, values):
        row = dict(zip((column[0] for column in cursor.description), values))
        for key, value in row.items():
            if value is not None and key.endswith('_at'):
                row[key] = datetime.fromisoformat(value)
            elif value is not None and (key == 'meta' or key.endswith('_ref')):
                row[key] = json.loads(value)
        return row

    @contextlib.contextmanager
    def transaction(self, scope, **kwargs):
        with self.db:
            yield self

    read_snapshot = transaction

    def command(self, database, scope, project, kind, key, body, mutate):
        """Stand in for storage.commands.execute: run the mutation in one transaction."""
        with self.db:
            return mutate(self)

    def execute(self, sql, params=()):
        sql = sql.replace("convert_from(e.body,'UTF8')::jsonb #>> '{payload,detail,retry_actor}'",
                          "json_extract(convert_from(e.body,'UTF8'), '$.payload.detail.retry_actor')")
        sql = sql.replace("convert_from(e.body,'UTF8')::jsonb #>> '{payload,attempt}'",
                          "json_extract(convert_from(e.body,'UTF8'), '$.payload.attempt')")
        sql = sql.replace('unnest(%s::text[],%s::integer[]) wanted(id,attempt)',
                          '(SELECT ids.value AS id,nums.value AS attempt FROM json_each(%s) ids '
                          'JOIN json_each(%s) nums ON ids.key=nums.key) wanted')
        sql = sql.replace('%s::text', '%s').replace('::integer', '').replace('%s', '?')
        return self.db.execute(sql, tuple(json.dumps(value) if isinstance(value, list) else value for value in params))

    def _append(self, conn, scope, project, *, stream, version, kind, payload):
        conn.execute('INSERT INTO journal VALUES(%s,%s,%s,%s,%s,%s)',
                     (scope.workspace, project, stream, version, kind, json.dumps({'payload': payload}).encode()))
        return conn.execute('SELECT count(*) AS position FROM journal').fetchone()['position']


@contextlib.contextmanager
def _settling(fixture, settled):
    """Yield native reconcile with its attempt writes over a settled outcome."""
    from agentos.storage import planning_reconciliation as module
    blobs = SimpleNamespace(read_json=lambda value: value, put_json=lambda value: value)
    jobs = SimpleNamespace(graph=fixture.jobs.graph, blobs=blobs, service=None)
    with mock.patch.object(module, 'execute', fixture.command), \
            mock.patch.object(module, 'settle', return_value=settled), \
            mock.patch.object(module, '_job_authority', return_value=('owner', {'owner'})), \
            mock.patch('psycopg.types.json.Jsonb', json.dumps):
        yield lambda job_id, *, expected_version: module.reconcile(jobs, job_id, expected_version=expected_version)


class NativeRetryAttributionTest(unittest.TestCase):
    def test_pre_provider_fly_retry_reconciles_then_records_a_bounded_fourth_attempt(self):
        from agentos import planning_retry_transient as prt
        from tests.test_planning_retry_transient import _fly_failure

        for code in sorted(prt.FLY_PRE_PROVIDER_CODES):
            for attempt in (2, 3):
                with self.subTest(code=code, attempt=attempt), _NativeRetryFixture() as fixture:
                    error = {"code": "oracle.turn_timeout", "detail": _fly_failure(code)}
                    fixture.db.execute('UPDATE jobs SET current_attempt=?', (attempt,))
                    fixture.db.execute("UPDATE job_attempts SET attempt=?,error_code='worker_outcome_unknown',error_ref=?",
                                       (attempt, json.dumps(error)))
                    fixture.db.commit()
                    original = fixture.jobs.get('job')
                    now = original['finished_at'] + 1000
                    # Reconciliation is itself a numbered attempt. It must
                    # never let the subsequent retry cross the hard ceiling.
                    settled = (None, 'planning.reconciled_without_proposal',
                               {'disposition': 'fenced_without_proposal'})
                    with _settling(fixture, settled) as reconcile, \
                            mock.patch.object(fixture.jobs, 'reconcile_job', side_effect=reconcile):
                        report = prt.retry_transient(fixture.jobs, now=now)
                    job = fixture.jobs.get('job')
                    self.assertEqual(job['attempt'], 4)
                    if attempt == 3:
                        self.assertEqual(report[0]['reason'], 'attempts_exhausted')
                        self.assertEqual(job['status'], 'error')
                    else:
                        self.assertEqual(report, [{'job_id': 'job', 'code': code,
                                                   'action': 'retried', 'attempt': 4}])
                        for view in (job, job['attempts'][-1], fixture.jobs.snapshot()[0]):
                            self.assertEqual(view['retry_reason'], f'transient:{code}')
                            self.assertEqual(view['retry_kind'], 'auto')
                            self.assertEqual(view['retry_actor'], 'acting-principal')
                        # A fourth failure, including an owner label, cannot
                        # schedule a fifth attempt in any later sweep.
                        fixture.db.execute("UPDATE job_attempts SET status='error',error_code='oracle.turn_timeout',"
                                           "error_ref=?,finished_at=?,retry_reason='owner retry' WHERE attempt=4",
                                           (json.dumps(_fly_failure(code)), datetime.now().isoformat(' ')))
                        fixture.db.commit()
                        self.assertFalse(prt.will_retry(fixture.jobs.get('job'), now + 10000))
                    self.assertEqual(prt.retry_transient(fixture.jobs, now=now + 10000)[0]['reason'],
                                     'attempts_exhausted')
                    self.assertEqual(fixture.jobs.get('job')['attempt'], 4)

    def test_owner_retry_is_attributed_on_its_only_new_version(self):
        from agentos.storage.job_service import retry_service_job

        with _NativeRetryFixture() as fixture:
            first = fixture.jobs.get('job')
            retried = retry_service_job(SimpleNamespace(graph=fixture.jobs.graph), fixture.jobs, 'job')
            self.assertEqual(retried['version'], first['version'] + 1)
            expected = {'auto_retry': False, 'retry_kind': 'owner', 'retry_reason': 'owner retry',
                        'retry_actor': 'acting-principal'}
            for view in (retried, retried['attempts'][-1], fixture.jobs.snapshot()[0]):
                self.assertEqual({key: view[key] for key in expected}, expected)
            history = fixture.db.execute('SELECT version,body FROM journal').fetchall()
            self.assertEqual([row['version'] for row in history], [retried['version']])
            payload = json.loads(history[0]['body'])['payload']
            self.assertEqual(payload['attempt_row']['retry_kind'], 'owner')
            self.assertEqual(payload['attempt_row']['retry_reason'], 'owner retry')
            self.assertEqual(payload['detail']['retry_actor'], 'acting-principal')

    def _reconcile(self, fixture, settled):
        """Run native reconcile's attempt writes over a settled outcome."""
        fixture.db.execute("UPDATE job_attempts SET error_code='worker_outcome_unknown'")
        fixture.db.commit()
        with self.assertRaisesRegex(Exception, 'reconciliation_required'):
            fixture.jobs.retry('job', launch=False)
        with _settling(fixture, settled) as reconcile:
            return reconcile('job', expected_version=7)

    def test_a_rolled_back_publication_is_never_retried_and_may_be_dismissed(self):
        from agentos import planning_retry_transient as prt
        from agentos.storage.service_jobs import dismiss_reason
        outcomes = (
            ('partial_publication_rolled_back', 'planning.reconciled_without_proposal'),
            ('refused_adoption_rolled_back', 'planning.reconciled_without_proposal'),
            ('refused_adoption_rolled_back', 'storage.planning_view_stale'))
        for disposition, error in outcomes:
            with self.subTest(disposition=disposition, error=error), _NativeRetryFixture() as fixture:
                fixture.db.execute("UPDATE jobs SET kind='reply',association_type='conversation',"
                                   "association_id='rev-1'")
                fixture.db.commit()
                self._reconcile(fixture, (None, error, {'disposition': disposition}))
                job = fixture.jobs.get('job')
                self.assertEqual(job['error']['detail']['disposition'], disposition)
                later = time.time() + 3600
                self.assertTrue(prt.rolled_back(job))
                self.assertFalse(prt.will_retry(job, later))
                self.assertEqual(prt.retry_transient(fixture.jobs, now=later), [])
                self.assertEqual(fixture.jobs.get('job')['attempt'], 2)
                self.assertEqual(dismiss_reason(fixture.jobs.graph, job), 'publication_rolled_back')
                fixture.jobs.graph.neighbors.assert_not_called()
                with mock.patch('agentos.storage.job_details.execute', fixture.command):
                    outcome, dismissed = fixture.jobs.dismiss('job')
                self.assertEqual(outcome, 'dismissed')
                self.assertIsNotNone(dismissed['dismissed_at'])
                self.assertEqual(dismissed['attempt'], 2)

    def test_the_sweep_does_not_retry_a_job_its_reconciliation_rolled_back(self):
        from agentos import planning_retry_transient as prt
        for disposition in sorted(prt.ROLLED_BACK_DISPOSITIONS):
            with self.subTest(disposition=disposition), _NativeRetryFixture() as fixture:
                fixture.db.execute("UPDATE jobs SET kind='reply',association_type='conversation',"
                                   "association_id='rev-1'")
                fixture.db.execute("UPDATE job_attempts SET error_code='worker_outcome_unknown'")
                fixture.db.commit()
                settled = (None, 'planning.reconciled_without_proposal', {'disposition': disposition})
                later = time.time() + 3600
                self.assertTrue(prt.will_retry(fixture.jobs.get('job'), later))
                with _settling(fixture, settled) as reconcile, \
                        mock.patch.object(fixture.jobs, 'reconcile_job', side_effect=reconcile), \
                        mock.patch.object(fixture.jobs, 'retry') as retry:
                    report = prt.retry_transient(fixture.jobs, now=later)
                self.assertEqual(report, [{'job_id': 'job', 'code': 'worker_outcome_unknown',
                                           'action': 'reconciled', 'reason': 'rolled_back'}])
                retry.assert_not_called()
                job = fixture.jobs.get('job')
                self.assertEqual((job['status'], job['attempt']), ('error', 2))
                self.assertFalse(prt.will_retry(job, later))
                self.assertEqual(prt.retry_transient(fixture.jobs, now=later), [])

    def test_reconciled_attempt_stores_its_disposition(self):
        from agentos.oracle.jobs import PERMANENTLY_INVALID_ERRORS
        outcomes = (
            (None, 'planning.reconciled_without_proposal', 'fenced_without_proposal'),
            (None, 'planning.reconciled_without_proposal', 'partial_publication_rolled_back'),
            (None, 'queued_idea.already_planned', 'partial_publication_rolled_back'),
            ({'state': 'PLANNING', 'conversation_id': 'c'}, None, 'publication_recovered'))
        for result, error, disposition in outcomes:
            with self.subTest(disposition=disposition, error=error), _NativeRetryFixture() as fixture:
                returned = self._reconcile(fixture, (result, error, {'disposition': disposition}))
                self.assertEqual(returned['disposition'], disposition)
                stored = fixture.db.execute('SELECT * FROM job_attempts WHERE attempt=2').fetchone()
                self.assertEqual(stored['error_ref']['disposition'], disposition)
                job = fixture.jobs.get('job')
                self.assertFalse(job['reconciliation_required'])
                self.assertEqual(job['retry_reason'], f'native reconciliation: {disposition}')
                if result is not None:
                    self.assertEqual((job['status'], job['result']), ('done', result))
                    continue
                self.assertEqual(job['attempts'][-1]['error']['detail']['disposition'], disposition)
                if error in PERMANENTLY_INVALID_ERRORS:
                    with mock.patch('agentos.storage.service_jobs.JobDetails'):
                        self.assertEqual(fixture.jobs.dismiss('job')[0], 'dismissed')
                else:
                    self.assertEqual(fixture.jobs.retry('job', launch=False)['status'], 'queued')

    def test_failed_retry_history_rolls_back_version_and_attempt(self):
        with _NativeRetryFixture() as fixture:
            with mock.patch('agentos.storage.job_history.append', side_effect=RuntimeError('history refused')):
                with self.assertRaisesRegex(RuntimeError, 'history refused'):
                    fixture.jobs.retry('job', launch=False)
            job = fixture.jobs.get('job')
            self.assertEqual((job['version'], job['attempt'], job['status']), (7, 1, 'error'))
            self.assertEqual(len(job['attempts']), 1)


def _fly_hosts(repository, names):
    from agentos.runner.remote import RemoteHost
    from tests.test_fly_exec import fly_entry
    return [RemoteHost.from_dict(fly_entry(repository, name=name, machine=f"e78400aa00000{index}"))
            for index, name in enumerate(names, 1)]


def _claude_reply(text, session):
    return "\n".join(json.dumps(line) for line in (
        {"type": "system", "subtype": "init", "session_id": session},
        {"type": "result", "subtype": "success", "is_error": False, "result": text, "session_id": session}))


class BusySessionHostReplayTest(NativeGraphCase):
    """A Build holding a conversation's session Machine does not hold its planning reply."""

    def setUp(self):
        super().setUp()
        self.state, self.repo = self.root / "state", self.root / "repo"
        self.state.mkdir()
        self.repo.mkdir()

    def test_a_busy_session_host_yields_to_a_free_host_with_the_opening_replay(self):
        from agentos.oracle import remote_turn
        from agentos.oracle.planner import _opening_replay
        from agentos.runner.host_lease import HostLease
        from tests.test_fly_exec import TurnMachines, machine
        from tests.test_oracle_transport_schema_conformance import TRANSPORTS

        class Machines(TurnMachines):
            """The in-memory worker with each host's own Machine id in its URL."""

            def http(self, method, url, body, headers, *, timeout):
                if url.endswith("/exec") or "/machines/" not in url:
                    return super().http(method, url, body, headers, timeout=timeout)
                self.advance(min(0.01, timeout))
                return 200, json.dumps(machine(machine_id=url.split("/machines/")[1].split("/")[0]))

        requests = []

        def transcript(request):
            if not requests:
                requests.append((request, worker.elapsed))
            return _claude_reply(json.dumps({"kind": "message", "text": "Answered.", "mission": None}),
                                 "sess-2")
        worker = Machines(transcript)
        home, two = _fly_hosts(self.repo, ("fly-home", "fly-two"))
        make_delegate, _stream = TRANSPORTS["claude"]
        transport = remote_turn.FlyOracleTransport(make_delegate(self.state), home, state_root=self.state,
                                                   fly=worker.transport(self.state), alternates=(two,))
        sessions = self.state / remote_turn.SESSION_HOSTS
        sessions.mkdir()
        old = remote_turn.session_key("claude", "sess-1")
        (sessions / f"{old}.json").write_text(json.dumps({"host": "fly-home"}))
        build = HostLease(self.state, "fly-home")
        self.assertTrue(build.acquire(0.0))
        self.addCleanup(build.release)
        graph = self.graph
        opening = _opening_replay("Plan the opening idea.", "Opening answer.")
        with mock.patch.object(transport, "_snapshot", return_value=b"snapshot"), \
                mock.patch.object(transport, "_call", wraps=transport._call) as call:
            turn = Planner(graph, {"claude": transport}, {"claude"})._resume_turn(
                transport, prompt="The owner's current reply.", thread_id="sess-1",
                replay=lambda: _opening_replay("Plan the opening idea.", "Opening answer."),
                conversation_id="conversation-1", workdir=self.repo)
        self.assertEqual(turn.thread_id, "sess-2")
        self.assertEqual(worker.launches, 1, "the busy session host never staged a turn")
        (request, launched_at), = requests
        self.assertGreaterEqual(launched_at, remote_turn.SESSION_AFFINITY_SECONDS)
        self.assertLess(launched_at, remote_turn.SESSION_AFFINITY_SECONDS + 5)
        self.assertNotIn("--resume", request["argv"])
        self.assertIn(opening + "\n\nThe owner's current reply.", request["prompt"])
        machines = {args[0] for args, _ in call.call_args_list
                    if args[1] in (remote_turn._LAUNCH, remote_turn._SAVE_SESSION)}
        self.assertEqual(machines, {"e78400aa000002"}, "the fresh session ran on fly-two")
        new = remote_turn.session_key("claude", "sess-2")
        self.assertEqual(json.loads((sessions / f"{new}.json").read_text())["host"], "fly-two")
        self.assertEqual(json.loads((sessions / f"{old}.json").read_text())["host"], "fly-home")
        self.assertFalse(HostLease.held(self.state, "fly-two"))
        self.assertTrue(build.held_by_me, "the Build keeps its Machine")
        lost = list(graph.iter_events_with_kind_prefix(kind_prefix="oracle.session_lost"))
        self.assertEqual([event.payload["thread_id"] for event in lost], ["sess-1"])


class _PlanningWorkerFixture:
    """A native PlanningWorker running one queued reply job over _NativeRetryFixture, without a socket."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="agentos-planning-worker-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.state = self.root / "state"
        self.state.mkdir()

    @contextlib.contextmanager
    def worker(self, handler, *, published=False):
        from agentos.storage.service_jobs import ServiceJobs
        with _NativeRetryFixture() as fixture:
            fixture.db.execute("UPDATE jobs SET kind='reply',association_type='conversation',"
                               "association_id='rev-1'")
            fixture.db.execute("UPDATE job_attempts SET status='queued',finished_at=NULL,error_code=NULL")
            fixture.db.commit()
            blobs = SimpleNamespace(read_json=lambda value: value, put_json=lambda value: value,
                                    put=lambda value: {"body": value.decode()})
            fixture.jobs = ServiceJobs(SimpleNamespace(graph=fixture.jobs.graph, state_root=self.state,
                _native_reconcile=SimpleNamespace(__self__=SimpleNamespace(blobs=blobs))))
            worker = fixture.jobs.worker
            worker.handlers, worker.on_failure = {"reply": handler}, None
            with mock.patch("agentos.storage.planning_worker.PlanningAttempt") as attempt, \
                    mock.patch("agentos.storage.planning_worker._WorkerLease"), \
                    mock.patch("agentos.storage.job_service.retry_allowed") as allowed, \
                    mock.patch("agentos.storage.node_reads.select", return_value=[]), \
                    mock.patch("psycopg.types.json.Jsonb", json.dumps):
                attempt.return_value.graph.return_value.planning_job_nodes.return_value = (
                    [object()] if published else [])
                yield fixture, worker, allowed

    def run_attempt(self, fixture, worker, token):
        """Claim the queued attempt (the stubbed claim SQL) and run it."""
        from datetime import timedelta
        job = fixture.db.execute("SELECT * FROM job_current").fetchone()
        self.assertEqual(job["status"], "queued")
        fixture.db.execute("UPDATE jobs SET claim_token=?,lease_until=?,version=version+1",
                           (token, (datetime.now() + timedelta(hours=1)).isoformat(" ")))
        fixture.db.execute("UPDATE job_attempts SET status='running',started_at=? WHERE attempt=?",
                           (datetime.now().isoformat(" "), job["current_attempt"]))
        fixture.db.commit()
        return worker.run_claimed("job", {"token": token, "attempt": job["current_attempt"],
                                          "request": {"conversation_id": "rev-1"}})

    def attempts(self, fixture):
        return [(row["attempt"], row["status"], row["error_code"], row["retry_kind"], row["retry_reason"])
                for row in fixture.db.execute("SELECT * FROM job_attempts ORDER BY attempt")]


class CapacityDeferralTest(_PlanningWorkerFixture, unittest.TestCase):
    """No eligible Machine free queues the planning job again; it is no unknown outcome."""

    def setUp(self):
        super().setUp()
        self.elapsed = 0.0

    def advance(self, seconds):
        self.elapsed += seconds

    def transport(self):
        from agentos.oracle.remote_turn import FlyOracleTransport
        hosts = _fly_hosts(self.root, ("fly-home", "fly-two"))
        delegate = SimpleNamespace(engine_id="claude", model=None, independent_review_eligible=True)
        fly = SimpleNamespace(_monotonic=lambda: self.elapsed, _sleep=self.advance)
        return FlyOracleTransport(delegate, hosts[0], state_root=self.state, fly=fly, alternates=hosts[1:])

    def builds(self, *names):
        from agentos.runner.host_lease import HostLease
        leases = {}
        for name in names:
            leases[name] = HostLease(self.state, name)
            self.assertTrue(leases[name].acquire(0.0))
            self.addCleanup(leases[name].release)
        return leases

    def test_failed_attempt_reports_the_handler_transcript_path(self):
        from agentos.storage.job_views import JobViews
        streams = []

        def handler(graph, request, job_id, stream):
            streams.append(stream)
            stream.write_text('{"failure": "handler crashed"}\n')
            raise RuntimeError("handler crashed")
        with self.worker(handler) as (fixture, worker, _):
            with self.assertLogs("agentos.storage.planning_worker", "ERROR"), \
                    self.assertRaisesRegex(RuntimeError, "handler crashed"):
                self.run_attempt(fixture, worker, "token-1")
            expected = self.state / "planning-streams" / "project" / "acting-principal" / "job-1.jsonl"
            self.assertEqual(streams, [expected])
            self.assertTrue(expected.is_absolute())
            self.assertIn("handler crashed", expected.read_text())
            job = fixture.jobs.get("job")
            self.assertEqual(job["status"], "error")
            for view in (job, job["attempts"][0], fixture.jobs.snapshot()[0]):
                self.assertEqual(view["stream_path"], str(expected))
            rootless = JobViews(fixture.jobs.graph, fixture.jobs.blobs)
            plain = rootless.read("job")
            for view in (plain, plain["attempts"][0], rootless.read()[0]):
                self.assertNotIn("stream_path", view)

    def test_queued_running_and_settled_attempts_have_no_stream_path(self):
        def assert_no_path(status):
            job = fixture.jobs.get("job")
            self.assertEqual(job["status"], status)
            for view in (job, job["attempts"][0], fixture.jobs.snapshot()[0]):
                self.assertNotIn("stream_path", view)

        def handler(graph, request, job_id, stream):
            assert_no_path("running")
            stream.write_text('{"result": "ok"}\n')
            return {"state": "PLANNING"}
        with self.worker(handler) as (fixture, worker, _):
            assert_no_path("queued")
            self.assertEqual(self.run_attempt(fixture, worker, "token-1"), {"state": "PLANNING"})
            assert_no_path("done")
            self.assertTrue((worker.stream_root / "job-1.jsonl").is_file())

    def test_contention_requeues_every_attempt_and_freed_capacity_completes(self):
        from agentos.oracle.remote_turn import CAPACITY_UNAVAILABLE
        from agentos.planning_retry_transient import will_retry
        transport = self.transport()
        leases = self.builds("fly-home", "fly-two")
        streams = []

        def handler(graph, request, job_id, stream):
            streams.append(stream)
            stream.write_text(json.dumps({"attempt": len(streams)}) + "\n")
            transport._turn.thread_id = None
            host, lease = transport._claim_host("k" * 64, 60.0)
            lease.release()
            return {"state": "PLANNING", "conversation_id": request["conversation_id"], "host": host.name}
        capacity = (CAPACITY_UNAVAILABLE, "auto", "capacity: " + CAPACITY_UNAVAILABLE)
        with self.worker(handler) as (fixture, worker, allowed):
            for token in ("token-1", "token-2"):
                with self.assertRaises(OracleError) as caught:
                    self.run_attempt(fixture, worker, token)
                self.assertEqual(caught.exception.code, CAPACITY_UNAVAILABLE)
                job = fixture.jobs.get("job")
                self.assertEqual(job["status"], "queued", "the next attempt waits for the job loop")
                self.assertFalse(job["reconciliation_required"])
                self.assertEqual((job["retry_kind"], job["retry_actor"]), ("auto", "acting-principal"))
                self.assertFalse(will_retry(job["attempts"][-2], time.time()),
                                 "the transient sweep never counts a deferral against its budget")
                self.assertNotIn("stream_path", job)
                self.assertNotIn("stream_path", job["attempts"][-1])
            self.assertEqual(allowed.call_count, 4,
                             "each retry rechecks the retired association before and after its write")
            self.assertEqual(self.attempts(fixture), [
                (1, "error", *capacity[:1], None, None), (2, "error", *capacity), (3, "queued", None, *capacity[1:])])
            leases["fly-two"].release()
            result = self.run_attempt(fixture, worker, "token-3")
            self.assertEqual(result["host"], "fly-two")
            job = fixture.jobs.get("job")
            self.assertEqual((job["status"], job["attempt"]), ("done", 3))
            self.assertNotIn("stream_path", job)
            self.assertEqual(streams, [worker.stream_root / f"job-{number}.jsonl" for number in (1, 2, 3)])
            self.assertEqual([item.get("stream_path") for item in job["attempts"]],
                             [str(streams[0]), str(streams[1]), None])
            self.assertNotIn("stream_path", job["attempts"][2])
            self.assertEqual([json.loads(path.read_text()) for path in streams],
                             [{"attempt": number} for number in (1, 2, 3)])
            self.assertNotIn("worker_outcome_unknown", [row[2] for row in self.attempts(fixture)])

    def test_a_deferral_after_publication_keeps_the_reconciled_transient_path(self):
        from agentos.oracle.remote_turn import CAPACITY_UNAVAILABLE
        from agentos.planning_retry_transient import transient_code

        def handler(graph, request, job_id, stream):
            raise OracleError(CAPACITY_UNAVAILABLE, "fly host fly-home busy for 1500s")
        with self.worker(handler, published=True) as (fixture, worker, allowed):
            with self.assertRaises(OracleError):
                self.run_attempt(fixture, worker, "token-1")
            job = fixture.jobs.get("job")
            self.assertEqual((job["status"], job["attempt"]), ("error", 1))
            self.assertTrue(job["reconciliation_required"])
            self.assertEqual(job["error"]["detail"]["cause"], CAPACITY_UNAVAILABLE)
            self.assertEqual(transient_code(job["error"]), "oracle.transport_unavailable")
            allowed.assert_not_called()

    def test_a_lost_race_for_the_selected_host_defers_instead_of_failing(self):
        from agentos.oracle import remote_turn
        from agentos.runner.host_lease import HostLease
        transport = self.transport()
        self.builds("fly-home")
        rival = HostLease(self.state, "fly-two")
        self.addCleanup(rival.release)
        real = HostLease.acquire

        def contended(lease, wait_seconds, **options):
            # Another core takes fly-two between this turn's choice and its lease.
            if lease.path.stem == "fly-two" and lease is not rival:
                rival.acquire(0.0)
            return real(lease, wait_seconds, **options)

        def handler(graph, request, job_id, stream):
            transport._turn.thread_id = None
            with mock.patch.object(HostLease, "acquire", contended):
                transport._claim_host("k" * 64, 45.0)
        with self.worker(handler) as (fixture, worker, allowed):
            with self.assertRaises(OracleError) as caught:
                self.run_attempt(fixture, worker, "token-1")
            self.assertEqual(caught.exception.code, remote_turn.CAPACITY_UNAVAILABLE)
            self.assertEqual(fixture.jobs.get("job")["status"], "queued")
            self.assertEqual(self.attempts(fixture)[0][2], remote_turn.CAPACITY_UNAVAILABLE)


class RateLimitedTurnRetryTest(_PlanningWorkerFixture, unittest.TestCase):
    """A Codex turn refused with HTTP 429 is reconciled and queued again by the
    transient sweep; any other turn failure stays failed for a person."""

    @contextlib.contextmanager
    def failed_turn(self, stderr):
        """Run the queued job through PlanningWorker over a Codex transport whose turn exits with ``stderr``."""
        transport = _FailingTransport("oracle.turn_failed", {"exit": 1, "stderr": stderr, "stream": ""})
        transport.engine_id = "codex"

        def handler(graph, request, job_id, stream):
            return transport.run_turn(prompt="plan", workdir=self.root, stream_path=stream)
        with self.worker(handler) as (fixture, worker, _):
            with self.assertRaises(OracleError) as caught:
                self.run_attempt(fixture, worker, "token-1")
            self.assertEqual(caught.exception.code, "oracle.turn_failed")
            job = fixture.jobs.get("job")
            self.assertEqual((job["status"], job["attempt"], job["error"]["code"]),
                             ("error", 1, "worker_outcome_unknown"))
            self.assertEqual(job["error"]["detail"]["detail"]["stderr"], stderr)
            yield fixture, job

    def test_a_429_turn_is_reconciled_and_queued_as_attempt_two(self):
        from agentos import planning_retry_transient as prt
        with self.failed_turn("ERROR: unexpected status 429 Too Many Requests: rate limit reached") as (fixture, job):
            self.assertTrue(job["reconciliation_required"])
            self.assertEqual(prt.transient_code(job["error"]), prt.RATE_LIMITED)
            finished = job["finished_at"]
            [waiting] = prt.retry_transient(fixture.jobs, now=finished + 60)
            self.assertEqual((waiting["code"], waiting["action"]), (prt.RATE_LIMITED, "waiting"))
            settled = (None, "planning.reconciled_without_proposal", {"disposition": "fenced_without_proposal"})
            with _settling(fixture, settled) as reconcile, \
                    mock.patch.object(fixture.jobs, "reconcile_job", side_effect=reconcile) as reconciled:
                report = prt.retry_transient(fixture.jobs, now=finished + prt.BACKOFF_SECONDS[0] + 1)
            reconciled.assert_called_once_with("job", expected_version=job["version"])
            self.assertEqual(report, [{"job_id": "job", "code": prt.RATE_LIMITED, "action": "retried", "attempt": 2}])
            retried = fixture.jobs.get("job")
            self.assertEqual(retried["status"], "queued")
            for view in (retried, retried["attempts"][-1], fixture.jobs.snapshot()[0]):
                self.assertEqual((view["retry_kind"], view["retry_reason"]), ("auto", "transient:oracle.rate_limited"))
            # Reconciliation records its own settled attempt before the retry.
            self.assertEqual(self.attempts(fixture), [
                (1, "error", "worker_outcome_unknown", None, None),
                (2, "error", "planning.reconciled_without_proposal", "manual",
                 "native reconciliation: fenced_without_proposal"),
                (3, "queued", None, "auto", "transient:oracle.rate_limited")])

    def test_a_turn_failure_without_a_429_stays_failed(self):
        from agentos import planning_retry_transient as prt
        for stderr in ("error: exit status 1: thread panicked", "You've hit your usage limit. Try again later."):
            with self.subTest(stderr=stderr), self.failed_turn(stderr) as (fixture, job):
                self.assertIsNone(prt.transient_code(job["error"]))
                later = job["finished_at"] + 3600
                self.assertFalse(prt.will_retry(job, later))
                with mock.patch.object(fixture.jobs, "reconcile_job") as reconciled:
                    self.assertEqual(prt.retry_transient(fixture.jobs, now=later), [])
                reconciled.assert_not_called()
                self.assertEqual(self.attempts(fixture), [(1, "error", "worker_outcome_unknown", None, None)])


class _ConversationEdges:
    """Stub the mock ProjectGraph's neighbors and mission_rows over plain edges."""

    def __init__(self, graph, types):
        self.types, self.edges, self.states = dict(types), [], {}
        graph.neighbors, graph.mission_rows = self.neighbors, self.mission_rows

    def neighbors(self, node_id, *, edge_type=None, direction='out', kind='asserted'):
        near, far = (0, 1) if direction == 'out' else (1, 0)
        return [(SimpleNamespace(src=edge[0], dst=edge[1], type=edge[2]),
                 SimpleNamespace(id=edge[far], type=self.types[edge[far]]))
                for edge in self.edges if edge[near] == node_id and edge_type in (None, edge[2])]

    def mission_rows(self, *, mission_ids, limit):
        return [{'mission_id': mission, 'state': self.states[mission]}
                for mission in mission_ids[:limit] if mission in self.states]


class ObsoleteJobDismissalTest(unittest.TestCase):
    """A failed reply job whose Conversation moved on may be dismissed by its owner."""

    def _failed_reply(self, fixture, **types):
        fixture.db.execute("UPDATE jobs SET kind='reply',association_type='conversation',association_id='rev-1'")
        fixture.db.commit()
        return _ConversationEdges(fixture.jobs.graph, {'rev-1': 'Conversation', **types})

    def _dismiss(self, fixture):
        with mock.patch('agentos.storage.job_details.execute', fixture.command):
            return fixture.jobs.dismiss('job')

    def test_a_superseded_conversation_revision_makes_its_failed_reply_dismissible(self):
        from agentos.storage.service_jobs import dismiss_reason
        with _NativeRetryFixture() as fixture:
            edges = self._failed_reply(fixture, **{'rev-2': 'Conversation'})
            outcome, job = self._dismiss(fixture)
            self.assertEqual((outcome, job['dismissed_at']), ('ineligible', None))
            self.assertIsNone(dismiss_reason(fixture.jobs.graph, job))
            edges.edges.append(('rev-2', 'rev-1', 'supersedes'))
            self.assertEqual(dismiss_reason(fixture.jobs.graph, job), 'conversation_superseded')
            outcome, job = self._dismiss(fixture)
            self.assertEqual(outcome, 'dismissed')
            self.assertIsNotNone(job['dismissed_at'])
            self.assertEqual((job['status'], job['error']['code']), ('error', 'oracle.transport_unavailable'))

    def test_a_reply_whose_proposed_missions_are_all_final_may_be_dismissed(self):
        from agentos import transitions
        from agentos.storage.service_jobs import dismiss_reason
        for final in sorted(transitions.FINAL_STATES):
            with self.subTest(final=final), _NativeRetryFixture() as fixture:
                edges = self._failed_reply(fixture, **{'rev-0': 'Conversation', 'm-1': 'Mission',
                                                       'm-2': 'Mission', 'm-3': 'Mission'})
                # rev-1 is the current head: it supersedes rev-0 and nothing supersedes it.
                edges.edges += [('rev-1', 'rev-0', 'supersedes'), ('rev-0', 'm-1', 'proposes'),
                                ('rev-1', 'm-2', 'proposes'), ('rev-1', 'm-3', 'proposes')]
                edges.states.update({'m-1': transitions.MERGED, 'm-2': transitions.RUNNING})
                outcome, job = self._dismiss(fixture)
                self.assertEqual((outcome, job['dismissed_at']), ('ineligible', None))
                edges.states['m-1'] = transitions.RUNNING
                edges.states['m-2'] = final
                self.assertEqual(self._dismiss(fixture)[0], 'ineligible')
                # m-3 has no mission row, so it does not hold the job open.
                edges.states['m-1'] = transitions.CANCELLED
                self.assertEqual(dismiss_reason(fixture.jobs.graph, job), 'proposals_final')
                outcome, job = self._dismiss(fixture)
                self.assertEqual(outcome, 'dismissed')
                self.assertIsNotNone(job['dismissed_at'])

    def test_a_current_conversation_without_proposals_stays_ineligible(self):
        from agentos.storage.service_jobs import dismiss_reason
        with _NativeRetryFixture() as fixture:
            self._failed_reply(fixture)
            outcome, job = self._dismiss(fixture)
            self.assertEqual((outcome, job['dismissed_at']), ('ineligible', None))
            self.assertIsNone(dismiss_reason(fixture.jobs.graph, job))

    def test_an_unfailed_job_is_never_dismissed_even_when_obsolete(self):
        from agentos.storage.database import StorageError
        from agentos.storage.job_details import JobDetails
        from agentos.storage.service_jobs import dismiss_reason
        with _NativeRetryFixture() as fixture:
            edges = self._failed_reply(fixture, **{'rev-2': 'Conversation'})
            edges.edges.append(('rev-2', 'rev-1', 'supersedes'))
            fixture.db.execute("UPDATE job_attempts SET status='queued',error_code=NULL,finished_at=NULL")
            fixture.db.commit()
            job = fixture.jobs.get('job')
            self.assertIsNone(dismiss_reason(fixture.jobs.graph, job))
            self.assertEqual(self._dismiss(fixture)[0], 'ineligible')
            details = JobDetails(fixture, fixture.jobs.blobs)
            with mock.patch('agentos.storage.job_details.execute', fixture.command), \
                    self.assertRaisesRegex(StorageError, 'job_dismissal_ineligible'):
                details.dismiss(fixture.jobs.graph.scope, 'project', 'job', expected_version=7,
                                key='dismiss:job:7', obsolete=True)
            self.assertIsNone(fixture.jobs.get('job')['dismissed_at'])


def _blocked_detail(checks):
    """The spec_readiness_blocked detail when no correction changes the blocks."""
    return {"first_blocking_checks": checks,
            "post_correction_blocking_checks": checks}


def _wait_job_status(jobs, job_id, status):
    last = {}

    def reached():
        last["record"] = jobs.get(job_id)
        return last["record"] if last["record"]["status"] == status else None

    return wait_until(
        reached,
        describe=lambda: f"job did not become {status}: {last.get('record')}",
        evidence=lambda: last.get("record"))


class NativeKimiPlanningJobTest(NativeGraphCase):
    """A Kimi-framed proposal through a native planning job."""

    def setUp(self):
        super().setUp()
        self.configure_native_state()
        policy_api.reset_store()
        self.addCleanup(policy_api.reset_store)

    def _kimi_proposal(self):
        criterion = "README.md contains the requested greeting"
        delivery = {"title": "Add README greeting"}
        if "endpoint" in TURN_SCHEMA["properties"]["mission"]["properties"]["delivery"]["properties"]:
            delivery["endpoint"] = "pull_request"
        if "integrate_upstream" in TURN_SCHEMA["properties"]["mission"]["properties"]["delivery"]["properties"]:
            delivery["integrate_upstream"] = None
        return {
            "kind": "proposal",
            # The replayed failure carried a detailed proposal longer than
            # KimiAdapter's ordinary 4,000-character display tail.
            "text": "The repository evidence is decisive. " * 140,
            # Native planning records the idea's whole scope and what the
            # mission covers before it publishes a first proposal.
            "requirements": [{"id": "R1", "text": criterion}],
            "mission": {
                "covers": ["R1"],
                "goal": "Add a greeting to the repository overview",
                "outcome": "README.md contains hello",
                "why": "The fully specified idea requests one text change",
                "included_scope": ["update README.md"],
                "excluded_scope": ["application code"],
                "writable_paths": ["README.md"],
                "verification_commands": [
                    ["/usr/bin/grep", "-q", "hello", "README.md"]],
                "criteria_coverage": [[criterion]],
                "network": False,
                "limits": {"timeout_seconds": 120, "max_files": 1,
                           "max_diff_lines": 20},
                "delivery": delivery,
                "success_criteria": [criterion],
                "risks": [],
                "size_judgment": "docs-only",
                "executor": None,
                "execution_model": None,
                "execution_effort": None,
                "planning_effort": None,
                "reviewer_tier": None,
                "structure_growth_budget": None,
                "criterion_obligations": None,
            },
        }

    def _run_kimi_planning_job(self, proposal, expected_status):
        if expected_status == "done":
            from agentos.oracle.transport import _project_schema_checked_reply
            _project_schema_checked_reply(json.dumps(proposal), TURN_SCHEMA)
        root = Path(self.tmp.name) / f"kimi-replay-{time.time_ns()}"
        root.mkdir()
        (root / "README.md").write_text("fixture\n", encoding="utf-8")
        git(root, "init", "-q", "-b", "main")
        git(root, "add", "README.md")
        git(root, "-c", "user.name=t", "-c", "user.email=t@t",
            "commit", "-qm", "seed")
        content = (
            "The evidence settles the design fully.\n"
            "```json\n" + json.dumps(proposal) + "\n```")
        stream = "\n".join([
            json.dumps({"role": "assistant", "tool_calls": [{
                "type": "function", "id": "call-1",
                "function": {"name": "ReadFile", "arguments": "{}"},
            }]}),
            json.dumps({"role": "tool", "tool_call_id": "call-1",
                        "content": "README.md: fixture"}),
            json.dumps({"role": "assistant", "content": content}),
            json.dumps({"role": "meta", "type": "session.resume_hint",
                        "session_id": "kimi-session-1",
                        "content": "To resume this session"}),
        ])
        transport = KimiOracleTransport(executable=Path("/tmp/fake-kimi"))
        # ServiceJobs runs the turn through the real native service.
        service = self.make_service(
            oracle_transports={"kimi": transport}, engines={"kimi": object()})
        jobs = Jobs(service)
        self.addCleanup(jobs.close)
        policy_api.set_value("planning.auto_retry_attempts", 0, actor="test")
        with mock.patch(
                "agentos.oracle.transport._run_streaming",
                return_value=(stream, 0, "")):
            job_id = jobs.submit(kind="new_idea", request={
                "idea_text": "Add hello to README.md",
                "repo_root": root.as_posix(), "engine": "kimi",
                "execution_engine": "kimi",
            })
            return _wait_job_status(jobs, job_id, expected_status)

    def test_kimi_framed_proposal_planning_job_reaches_spec_ready(self):
        done = self._run_kimi_planning_job(
            self._kimi_proposal(), "done")

        self.assertEqual(done["result"]["state"], "SPEC_READY")
        self.assertEqual(
            done["result"]["mission"]["goal"],
            "Add a greeting to the repository overview")
        self.assertEqual(done["request"]["engine"], "kimi")

    def test_kimi_framed_incomplete_proposal_still_fails_schema(self):
        proposal = self._kimi_proposal()
        del proposal["mission"]["reviewer_tier"]
        failed = self._run_kimi_planning_job(proposal, "error")

        self.assertEqual(
            failed["error"]["code"], "oracle.reply_schema_invalid")



def _turn_shape_error(graph):
    """The planner's own refusal of a JSON reply that carries no kind."""
    reply = json.dumps({"summary": "draft", "questions": ["which repo?"]})
    try:
        Planner(graph, {})._parse(reply)
    except OracleError as error:
        return error
    raise AssertionError("the planner accepted a reply with no kind")


class PlanningTurnRefusalTest(NativeGraphCase):
    """The planner's turn-shape refusal and how the native planning worker
    records a refused or crashed turn."""

    def _turn_shape_error(self):
        return _turn_shape_error(self.graph)

    def test_turn_shape_invalid_names_keys_and_kind(self):
        error = self._turn_shape_error()
        self.assertEqual(error.code, "oracle.turn_shape_invalid")
        self.assertEqual(error.detail, "keys=['questions', 'summary'] kind=None")
        with self.assertRaises(OracleError) as raised:
            Planner(self.graph, {})._parse(json.dumps(
                {"kind": "x" * 100, **{f"k{i:02d}": i for i in range(30)}}))
        detail = raised.exception.detail
        keys, kind = detail.split(" kind=")
        import ast
        self.assertEqual(len(ast.literal_eval(keys.removeprefix("keys="))), 20)
        self.assertEqual(kind, repr("x" * 100)[:60])

    def test_native_worker_records_turn_shape_invalid_not_unknown_outcome(self):
        error = self._turn_shape_error()
        self._assert_native_worker_refusal(error, str(error))

    def test_native_worker_records_reply_schema_invalid_with_excerpt(self):
        from agentos.oracle.transport import _project_schema_checked_reply
        with self.assertRaises(OracleError) as caught:
            _project_schema_checked_reply(
                '{"text": "missing kind"}', TURN_SCHEMA, thread_id="thread-1")
        error = caught.exception
        self.assertEqual(error.code, "oracle.reply_schema_invalid")
        self.assertEqual(error.detail["reply_excerpt"], '{"text": "missing kind"}')
        self._assert_native_worker_refusal(error, error.detail)

    def _assert_native_worker_refusal(self, error, expected_detail):
        from agentos.storage.planning_failures import REFUSAL_CODES
        from agentos.storage.planning_worker import PlanningWorker
        self.assertIn(error.code, REFUSAL_CODES)

        def handler(graph, request, job_id, stream):
            raise error
        worker = PlanningWorker(
            mock.Mock(), mock.Mock(), mock.Mock(), mock.Mock(),
            handlers={"plan_queued_idea": handler},
            stream_root=Path(self.tmp.name) / "streams")
        worker.jobs = mock.Mock()
        worker.jobs.get.return_value = {"kind": "plan_queued_idea", "id": "job-1"}
        claimed = {"token": "token-1", "request": {"idea_id": "idea-1"}, "attempt": 1}
        with mock.patch("agentos.storage.planning_worker.PlanningAttempt"), \
                mock.patch("agentos.storage.planning_worker._WorkerLease"):
            with self.assertRaises(OracleError):
                worker._run_claimed("job-1", claimed)
        finish = worker.jobs.finish.call_args
        self.assertEqual(finish.kwargs["error_code"], error.code)
        self.assertEqual(finish.kwargs["error_detail"], {
            "code": error.code, "detail": expected_detail})
        self.assertNotIn("result", finish.kwargs)

    def test_an_uncoded_handler_crash_logs_its_traceback(self):
        from agentos.storage.planning_worker import PlanningWorker

        def handler(graph, request, job_id, stream):
            raise AttributeError("'str' object has no attribute 'get'")
        worker = PlanningWorker(
            mock.Mock(), mock.Mock(), mock.Mock(), mock.Mock(),
            handlers={"plan_queued_idea": handler},
            stream_root=Path(self.tmp.name) / "streams")
        worker.jobs = mock.Mock()
        worker.jobs.get.return_value = {"kind": "plan_queued_idea", "id": "job-1"}
        claimed = {"token": "token-1", "request": {"idea_id": "idea-1"}, "attempt": 1}
        with mock.patch("agentos.storage.planning_worker.PlanningAttempt"), \
                mock.patch("agentos.storage.planning_worker._WorkerLease"), \
                self.assertLogs("agentos.storage.planning_worker", "ERROR") as logs:
            with self.assertRaises(AttributeError):
                worker._run_claimed("job-1", claimed)
        self.assertIn("Traceback", logs.output[0])
        self.assertIn("in handler", logs.output[0])
        self.assertEqual(worker.jobs.finish.call_args.kwargs["error_code"], "worker_outcome_unknown")


class NativePlannerRetryTest(NativeGraphCase):
    """The planner's bounded base-freshness and serve-skew retries. On the
    PostgreSQL core the planner runs inside a claimed planning-job attempt
    and reserves each retry against it; the job view lists them as
    automatic_retries."""

    def setUp(self):
        super().setUp()
        self.configure_native_state()
        policy_api.reset_store()
        self.addCleanup(policy_api.reset_store)

    def _planner_retry_fixture(self):
        from uuid import uuid4
        from agentos.storage.blobs import BlobStore
        from agentos.storage.job_views import JobViews
        from agentos.storage.jobs import JobStore
        from agentos.storage.planning_attempt import PlanningAttempt
        blobs = BlobStore(self.root / "blobs")
        store = JobStore(self.database, blobs)
        job_id = f"job-{uuid4().hex}"
        store.accept(self.scope, self.project, job_id=job_id, kind="plan_queued_idea",
                     request={"engine": "stub", "actor": str(self.scope.principal)})
        claimed = store.claim(self.scope, self.project, job_id, expected_version=0)
        attempt = PlanningAttempt(self.database, blobs, self.scope, self.project, job_id, claimed["token"])
        # The planner writes through the attempt's fenced graph, as it does
        # inside the native planning worker.
        self.graph = attempt.graph()
        planner = Planner(self.graph, {}, set())
        conversation = self.graph.put_node("Conversation", {
            "repository": {"root": "/repo", "base_commit": "a" * 40},
            "planning_snapshot": {
                "snapshot_root": "/snapshot", "commit": "a" * 40,
                "canonical_root": "/repo", "branch": "main", "slug": "repo",
            },
        }, {"creator": "test", "planning_job": job_id})
        jobs = SimpleNamespace(get=JobViews(self.graph, blobs).read)
        return jobs, job_id, planner, conversation

    def _stale_canonical_checkout(self):
        """A clean main whose already-observed origin/main is one commit ahead."""
        root = Path(self.tmp.name) / f"canonical-{time.time_ns()}"
        root.mkdir()
        git(root, "init", "-q", "-b", "main")
        (root / "tracked.txt").write_text("old\n", encoding="utf-8")
        git(root, "add", "tracked.txt")
        git(root, "-c", "user.name=t", "-c", "user.email=t@t",
            "commit", "-qm", "old")
        old = git(root, "rev-parse", "HEAD")
        git(root, "checkout", "-qb", "published")
        (root / "tracked.txt").write_text("new\n", encoding="utf-8")
        git(root, "add", "tracked.txt")
        git(root, "-c", "user.name=t", "-c", "user.email=t@t",
            "commit", "-qm", "new")
        new = git(root, "rev-parse", "HEAD")
        git(root, "update-ref", "refs/remotes/origin/main", new)
        git(root, "checkout", "-q", "main")
        return root, old, new

    def test_submit_spec_refreshes_before_repository_observation_without_fetch(self):
        root, _old, new = self._stale_canonical_checkout()
        planner = Planner(self.graph, {}, set())
        observed_heads = []
        from agentos.oracle import planner as planner_module
        real_observe = planner_module.observe_repository
        from agentos import git_inspection
        real_execute = git_inspection.execute
        commands = []

        def observe(selected):
            observed_heads.append(git(root, "rev-parse", "HEAD"))
            return real_observe(selected)

        def execute(argv, **kwargs):
            commands.append(tuple(argv))
            return real_execute(argv, **kwargs)

        with mock.patch(
                "agentos.oracle.planner.observe_repository",
                side_effect=observe), mock.patch(
                "agentos.git_inspection.execute", side_effect=execute), \
                mock.patch.object(
                    planner, "_advance", return_value={"state": "SPEC_READY"}):
            result = planner.import_spec(
                spec={"goal": "owner spec"}, repo_root=str(root))

        self.assertEqual(result["state"], "SPEC_READY")
        self.assertEqual(observed_heads, [new])
        self.assertFalse(any("fetch" in command for command in commands))

    def test_freshness_only_block_reobserves_base_once_with_provenance(self):
        jobs, job_id, planner, conversation = self._planner_retry_fixture()
        block = {"id": "base_freshness", "status": "stale-overlap",
                 "severity": "blocking", "remedy": "observe origin/main"}
        fresh_repository = {"root": "/repo", "base_commit": "b" * 40,
                            "base_branch": "main", "slug": "repo"}
        from agentos.mission import compile_mission_obligations
        stale = {"obligations": ["README.md@old-base"]}
        composable = {**_composable_mission(conversation.payload["repository"]),
                      "obligation_contract": stale}
        with mock.patch.object(
                planner, "_refresh_stale_planning_snapshot",
                return_value={**conversation.payload["planning_snapshot"],
                              "commit": "b" * 40}), mock.patch.object(
                planner, "_bound_snapshot",
                return_value=(fresh_repository, Path("/fresh-snapshot"))):
            recovered = planner._retry_fresh_readiness(
                conversation, composable, [block], job_id)

        self.assertEqual(recovered[0]["repository"], fresh_repository)
        self.assertEqual(recovered[0]["goal"], "same")
        # The old contract named the old base; the rebase recompiles it.
        expected = {**composable, "repository": fresh_repository}
        expected.pop("obligation_contract")
        self.assertNotEqual(recovered[0]["obligation_contract"], stale)
        self.assertEqual(recovered[0]["obligation_contract"],
                         compile_mission_obligations(expected))
        self.assertEqual(recovered[1], "/fresh-snapshot")
        retries = jobs.get(job_id)["automatic_retries"]
        self.assertEqual(len(retries), 1)
        self.assertEqual(retries[0]["retry_class"], "base_freshness")
        self.assertEqual(retries[0]["trigger"], {"readiness_block": block})

    def test_freshness_refresh_publishes_mission_with_fresh_contract(self):
        jobs, job_id, planner, conversation = self._planner_retry_fixture()
        block = {"id": "base_freshness", "status": "stale-overlap",
                 "severity": "blocking", "remedy": "observe origin/main"}
        fresh_repository = {"root": "/repo", "base_commit": "b" * 40,
                            "base_branch": "main", "slug": "repo"}
        from agentos.mission import (compile_mission_obligations,
                                     obligation_contract_problems)
        conversation = self.graph.put_node(
            "Conversation", {**conversation.payload, "engine": "stub"},
            {"creator": "test", "planning_job": job_id})
        stale = _composable_mission(conversation.payload["repository"])
        compile_mission_obligations(stale)
        published = []
        put_node = self.graph.put_node

        def capture(node_type, payload, *args, **kwargs):
            if node_type == "Mission":
                published.append(json.loads(json.dumps(payload)))
            return put_node(node_type, payload, *args, **kwargs)

        with mock.patch.object(
                planner, "_validated_mission", return_value=stale), \
                mock.patch("agentos.oracle.planner._readiness_gated",
                           return_value=True), \
                mock.patch.object(
                    planner, "_readiness_verdict",
                    return_value={"ready": False, "checks": [block]}), \
                mock.patch.object(
                    planner, "_refresh_stale_planning_snapshot",
                    return_value={**conversation.payload["planning_snapshot"],
                                  "commit": "b" * 40}), \
                mock.patch.object(
                    planner, "_bound_snapshot",
                    return_value=(fresh_repository, Path("/fresh-snapshot"))), \
                mock.patch("agentos.oracle.planner.spec_gate.evaluate",
                           return_value={"ready": True, "checks": []}), \
                mock.patch("agentos.oracle.planner.policy_mod.fast_path_enabled",
                           return_value=True), \
                mock.patch.object(self.graph, "put_node", side_effect=capture):
            planner._advance(
                conversation,
                {"kind": "proposal", "mission": {"goal": "same"},
                 "proposal_source": "model"},
                idea=None, planning_job_id=job_id)

        self.assertEqual(len(published), 1)
        payload = published[0]
        self.assertEqual(payload["repository"]["base_commit"], "b" * 40)
        self.assertEqual(obligation_contract_problems(payload), [])

    def test_mixed_readiness_blocks_do_not_retry_freshness(self):
        jobs, job_id, planner, conversation = self._planner_retry_fixture()
        blocks = [
            {"id": "base_freshness", "severity": "blocking"},
            {"id": "canonical_preflight", "severity": "blocking"},
        ]
        recovered = planner._retry_fresh_readiness(
            conversation, {"repository": conversation.payload["repository"]},
            blocks, job_id)
        self.assertIsNone(recovered)
        self.assertEqual(jobs.get(job_id)["automatic_retries"], [])

    def test_persistent_freshness_failure_stops_after_three_retries(self):
        jobs, job_id, planner, conversation = self._planner_retry_fixture()
        block = {"id": "base_freshness", "status": "still-stale",
                 "severity": "blocking"}
        mission = {"repository": {"root": "/repo", "base_commit": "a" * 40,
                                  "slug": "btmerr/agent-os-v1"}}
        readiness = {"ready": False, "checks": [block]}
        with mock.patch.object(
                planner, "_canonical_mission", return_value=mission), \
                mock.patch.object(
                    planner, "_validate_proposal_once_more_for_serve_skew",
                    return_value=[]), \
                mock.patch.object(
                    planner, "_reobserve_readiness_base",
                    return_value=(mission, "/fresh")) as reobserve, \
                mock.patch(
                    "agentos.oracle.planner.spec_gate.evaluate",
                    return_value=readiness) as evaluate:
            with self.assertRaises(OracleError) as raised:
                planner._advance(
                    conversation,
                    {"kind": "proposal", "mission": {"goal": "same"},
                     "proposal_source": "model"},
                    idea=None, planning_job_id=job_id)

        self.assertEqual(raised.exception.code,
                         "oracle.spec_readiness_blocked")
        self.assertEqual(raised.exception.detail,
                         _blocked_detail([{**block, "remedy": None}]))
        self.assertEqual(evaluate.call_count, 4)
        self.assertEqual(reobserve.call_count, 3)
        retries = jobs.get(job_id)["automatic_retries"]
        self.assertEqual(len(retries), 3)
        self.assertEqual(
            [retry["retry_class"] for retry in retries],
            ["base_freshness"] * 3)

    def test_mixed_readiness_failure_reports_every_block_without_retry(self):
        jobs, job_id, planner, conversation = self._planner_retry_fixture()
        blocks = [
            {"id": "base_freshness", "status": "stale",
             "severity": "blocking", "remedy": "observe main"},
            {"id": "canonical_preflight", "status": "blocked",
             "severity": "blocking", "remedy": "fix proof"},
        ]
        mission = {"repository": {"root": "/repo", "base_commit": "a" * 40,
                                  "slug": "btmerr/agent-os-v1"}}
        with mock.patch.object(
                planner, "_canonical_mission", return_value=mission), \
                mock.patch.object(
                    planner, "_validate_proposal_once_more_for_serve_skew",
                    return_value=[]), \
                mock.patch.object(
                    planner, "_reobserve_readiness_base") as reobserve, \
                mock.patch(
                    "agentos.oracle.planner.spec_gate.evaluate",
                    return_value={"ready": False, "checks": blocks}):
            with self.assertRaises(OracleError) as raised:
                planner._advance(
                    conversation,
                    {"kind": "proposal", "mission": {"goal": "same"},
                     "proposal_source": "model"},
                    idea=None, planning_job_id=job_id)

        self.assertEqual(raised.exception.code,
                         "oracle.spec_readiness_blocked")
        self.assertEqual(raised.exception.detail, _blocked_detail(blocks))
        reobserve.assert_not_called()
        self.assertEqual(jobs.get(job_id)["automatic_retries"], [])

    def test_serve_skew_waits_and_retries_validation_once(self):
        jobs, job_id, planner, _conversation = self._planner_retry_fixture()
        mission = {"repository": {"base_commit": "b" * 40}}
        with mock.patch.dict(
                os.environ, {"AGENTOS_BUILD_COMMIT": "a" * 40}), \
                mock.patch("agentos.oracle.planner.validate_mission_payload",
                           side_effect=[["invalid:routing.selection"], []]) as validate, \
                mock.patch.object(
                    planner, "_wait_for_deployment_convergence") as wait:
            problems = planner._validate_proposal_once_more_for_serve_skew(
                mission, job_id)

        self.assertEqual(problems, [])
        self.assertEqual(validate.call_count, 2)
        wait.assert_called_once_with("b" * 40)
        retries = jobs.get(job_id)["automatic_retries"]
        self.assertEqual(retries[0]["retry_class"], "serve_build_skew")
        self.assertIn("invalid:routing.selection", json.dumps(retries[0]["trigger"]))
        # Native retries are reserved against the running attempt itself.
        self.assertEqual(retries[0]["attempt"], 1)

    def test_serve_skew_failure_is_recorded_but_not_retried_twice(self):
        jobs, job_id, planner, _conversation = self._planner_retry_fixture()
        failure = ["invalid:routing.snapshot"]
        mission = {"repository": {"base_commit": "b" * 40}}
        with mock.patch.dict(
                os.environ, {"AGENTOS_BUILD_COMMIT": "a" * 40}), \
                mock.patch("agentos.oracle.planner.validate_mission_payload",
                           side_effect=[failure, failure, failure]) as validate, \
                mock.patch.object(planner, "_wait_for_deployment_convergence"):
            self.assertEqual(
                planner._validate_proposal_once_more_for_serve_skew(
                    mission, job_id), failure)
            self.assertEqual(
                planner._validate_proposal_once_more_for_serve_skew(
                    mission, job_id), failure)
        self.assertEqual(validate.call_count, 3)
        self.assertEqual(len(jobs.get(job_id)["automatic_retries"]), 1)

    def test_routing_validation_without_confirmed_skew_does_not_retry(self):
        jobs, job_id, planner, _conversation = self._planner_retry_fixture()
        failure = ["invalid:routing.selection"]
        mission = {"repository": {"base_commit": "b" * 40}}
        with mock.patch.dict(
                os.environ, {"AGENTOS_BUILD_COMMIT": "b" * 40}), \
                mock.patch("agentos.oracle.planner.validate_mission_payload",
                           return_value=failure) as validate, \
                mock.patch.object(
                    planner, "_wait_for_deployment_convergence") as wait:
            self.assertEqual(
                planner._validate_proposal_once_more_for_serve_skew(
                    mission, job_id), failure)
        validate.assert_called_once_with(mission)
        wait.assert_not_called()
        self.assertEqual(jobs.get(job_id)["automatic_retries"], [])


class _ScriptedTransport:
    """Pops one canned Oracle turn per call, in order."""

    engine_id = "stub"

    def __init__(self, turns):
        self.turns = list(turns)

    def run_turn(self, *, prompt, workdir, thread_id=None, schema=None,
                 model=None, timeout_seconds=900, reasoning_effort=None,
                 stream_path=None):
        value = self.turns.pop(0)
        return OracleTurn("stub", "thread-1", json.dumps(value), 7, "")


class AlreadySatisfiedOutcomeTest(NativeGraphCase):
    """The Oracle's typed "already delivered" outcome: no fabricated
    proposal, a distinct terminal planning-job state, and the origin Idea
    auto-retired instead of left queued for a doomed re-plan."""

    def setUp(self):
        super().setUp()
        self.configure_native_state()
        policy_api.reset_store()

    def tearDown(self):
        policy_api.reset_store()

    def _wait(self, jobs, job_id, status):
        return _wait_job_status(jobs, job_id, status)

    def _digest_fixture_repo(self) -> str:
        """A tiny committed repo so the repository digest these planning
        jobs observe comes from a per-test tree, never the live checkout:
        under the parallel gate a concurrent shard can mutate the live tree
        mid-run and move the digest out from under a fixed verdict (the
        2026-08-06 flake class; see digest_fixture_repo in
        tests/test_planning_interview.py)."""
        root = Path(self.tmp.name) / "digest-fixture"
        root.mkdir()
        (root / "README.md").write_text("fixture\n", encoding="utf-8")
        git(root, "init", "-q", "-b", "main")
        git(root, "add", "-A")
        git(root, "-c", "user.name=t", "-c", "user.email=t@t",
            "commit", "-qm", "seed")
        return root.as_posix()

    def test_schema_and_parse_accept_already_satisfied_kind(self):
        self.assertIn(
            "already_satisfied", TURN_SCHEMA["properties"]["kind"]["enum"])
        planner = Planner(self.graph, {}, set())
        parsed = planner._parse(json.dumps(
            {"kind": "already_satisfied", "text": "evidence", "mission": None}))
        self.assertEqual(parsed["kind"], "already_satisfied")
        self.assertEqual(parsed["text"], "evidence")

    def test_already_satisfied_turn_finishes_job_done_and_retires_origin_idea(self):
        evidence = "Already delivered in mission 01M482Z; merged and verified."
        transport = _ScriptedTransport(
            [{"kind": "already_satisfied", "text": evidence, "mission": None}])
        # ServiceJobs needs the real service, so the native MissionService
        # plans and retires through its own path, not a stand-in.
        service = self.make_service(
            oracle_transports={"stub": transport}, engines={"stub": object()})
        jobs = Jobs(service)
        self.addCleanup(jobs.close)
        job_id = jobs.submit(kind="new_idea", request={
            "idea_text": "Add the feature already shipped upstream",
            "repo_root": self._digest_fixture_repo(), "engine": "stub"})
        done = self._wait(jobs, job_id, "done")
        self.assertEqual(done["result"]["state"], "ALREADY_SATISFIED")
        self.assertIsNone(done["error"])
        idea_id = done["result"]["idea_id"]
        self.assertIsNotNone(idea_id)
        idea = self.graph.head_of(idea_id)
        self.assertEqual(idea.payload["status"], "retired")
        self.assertEqual(idea.payload["retirement_reason"], evidence)

    def test_already_retired_race_settles_job_done_without_error(self):
        transport = _ScriptedTransport([
            {"kind": "already_satisfied",
             "text": "already delivered elsewhere", "mission": None}])
        # ServiceJobs needs the real service; the race is the retirement
        # call that finds the Idea already retired.
        service = self.make_service(
            oracle_transports={"stub": transport}, engines={"stub": object()})
        retire_calls = []

        def retire(graph, idea_id, message, *, actor, planning_job_id):
            retire_calls.append((idea_id, message, actor, planning_job_id))
            raise ServiceError("idea.already_retired")

        jobs = Jobs(service)
        self.addCleanup(jobs.close)
        with mock.patch("agentos.storage.queued_planning._retire_satisfied",
                        side_effect=retire):
            job_id = jobs.submit(kind="new_idea", request={
                "idea_text": "already retired elsewhere",
                "repo_root": self._digest_fixture_repo(), "engine": "stub"})
            done = self._wait(jobs, job_id, "done")
        self.assertEqual(done["result"]["state"], "ALREADY_SATISFIED")
        self.assertIsNone(done["error"])
        # Native planning writes a real Idea and retires it with the planner's message.
        self.assertEqual(
            retire_calls,
            [(done["result"]["idea_id"], "already delivered elsewhere", "oracle", job_id)])

    def test_reply_answering_interview_still_requires_proposal_kind(self):
        """already_satisfied must not become a second escape hatch from the
        one-reply interview rule: answering the batch still requires
        kind="proposal" (oracle.interview_proposal_required otherwise)."""
        transport = _ScriptedTransport([
            {"kind": "message", "text": "1. Should this ship with tests?"},
            {"kind": "already_satisfied", "text": "Done already in #123",
             "mission": None},
        ])
        planner = Planner(self.graph, {"stub": transport}, {"stub"})
        started = planner.start(
            idea_text="Add a feature",
            repo_root=self._digest_fixture_repo(), engine="stub")
        self.assertEqual(started["state"], "PLANNING")
        with self.assertRaises(OracleError) as raised:
            planner.reply(
                conversation_id=started["conversation_id"],
                user_message="Yes, include tests.")
        self.assertEqual(
            raised.exception.code, "oracle.interview_proposal_required")


class _FailingTransport:
    """Always raises the given typed OracleError, never a proposal."""

    engine_id = "stub"

    def __init__(self, code, detail=None):
        self.code, self.detail = code, detail

    def run_turn(self, **kwargs):
        raise OracleError(self.code, self.detail)


class PlanningClaimLifecycleTest(NativeGraphCase):
    """The planning-claim lifecycle settles honestly under every terminal
    plan_queued_idea job outcome: an ALREADY_SATISFIED verdict retires its
    origin idea instead of crashing into its own live job claim, and a
    terminally failed or interrupted planning job never strands its idea
    behind a claim no live job backs."""

    def setUp(self):
        # Named, not super(): PlanningReconciliationSettlementTest borrows it.
        NativeGraphCase.setUp(self)
        self.configure_native_state()
        policy_api.reset_store()

    def tearDown(self):
        policy_api.reset_store()

    def _wait(self, jobs, job_id, status):
        return _wait_job_status(jobs, job_id, status)

    def _digest_fixture_repo(self) -> str:
        root = Path(self.tmp.name) / "digest-fixture"
        root.mkdir()
        (root / "README.md").write_text("fixture\n", encoding="utf-8")
        git(root, "init", "-q", "-b", "main")
        git(root, "add", "-A")
        git(root, "-c", "user.name=t", "-c", "user.email=t@t",
            "commit", "-qm", "seed")
        return root.as_posix()

    def _service(self, transport=None):
        return self.make_service(
            oracle_transports={"stub": transport} if transport else {},
            engines={"stub": object()})

    def _job_store(self):
        from agentos.storage.blobs import BlobStore
        from agentos.storage.jobs import JobStore
        return JobStore(self.database, BlobStore(self.root / "blobs"))

    def _accept_claimed(self, job_id, idea_id):
        """A plan_queued_idea job for the Idea whose attempt 1 is running."""
        store = self._job_store()
        store.accept(self.scope, self.project, job_id=job_id, kind="plan_queued_idea", request={
            "idea_id": idea_id, "engine": "stub", "actor": str(self.graph.scope.principal)})
        return store.claim(self.scope, self.project, job_id, expected_version=0)

    def test_already_satisfied_via_plan_queued_idea_retires_without_crashing_into_own_claim(self):
        """The bug this fixes: _finish retires the origin idea BEFORE the
        job's own selected attempt flips to 'done' (so a reader never sees
        done-but-unretired), which means retire_idea's active-planning-job
        guard would otherwise find this exact job still 'running' and
        refuse — stranding the idea at status='planning' forever, since the
        owning process is alive and the lazy dead-pid recovery never fires."""
        evidence = "Already delivered upstream; merged and verified."
        transport = _ScriptedTransport(
            [{"kind": "already_satisfied", "text": evidence, "mission": None}])
        service = self._service(transport)
        raw = service.queue_idea(
            "improve docs", self._digest_fixture_repo(), "sam")
        idea_id = raw["id"]

        jobs = Jobs(service)
        self.addCleanup(jobs.close)
        job_id = jobs.submit(kind="plan_queued_idea", request={
            "idea_id": idea_id, "engine": "stub"})
        done = self._wait(jobs, job_id, "done")
        self.assertEqual(done["result"]["state"], "ALREADY_SATISFIED")
        self.assertIsNone(done["error"])
        idea = self.graph.head_of(idea_id)
        self.assertEqual(idea.payload["status"], "retired")
        self.assertEqual(idea.payload["retirement_reason"], evidence)

    def test_terminal_provider_failure_leaves_idea_immediately_plannable(self):
        """A non-retryable provider/transport failure must release the
        claim in the same pass that records the failure, so the very next
        plan attempt is accepted rather than rejected as already-claimed."""
        policy_api.set_value("planning.auto_retry_attempts", 0, actor="test")
        service = self._service(_FailingTransport("oracle.transport_reset"))
        raw = service.queue_idea(
            "improve docs", self._digest_fixture_repo(), "sam")
        idea_id = raw["id"]

        jobs = Jobs(service)
        self.addCleanup(jobs.close)
        job_id = jobs.submit(kind="plan_queued_idea", request={
            "idea_id": idea_id, "engine": "stub"})
        failed = self._wait(jobs, job_id, "error")
        # Native fences a turn that may have reached the provider; reconciliation releases its claim.
        self.assertEqual((failed["error"]["code"], failed["error"]["detail"]["code"]),
                         ("worker_outcome_unknown", "oracle.transport_reset"))
        jobs.reconcile_job(job_id, expected_version=failed["version"])
        self.assertEqual(
            self.graph.head_of(idea_id).payload["status"], "queued")

        # Accepted immediately: a stuck claim would raise
        # queued_idea.already_planned instead of reaching the transport.
        replan = jobs.submit(kind="plan_queued_idea", request={
            "idea_id": idea_id, "engine": "stub"})
        raised = self._wait(jobs, replan, "error")
        # Native fences the replan too; its reconciliation returns the Idea to the queue.
        self.assertEqual((raised["error"]["code"], raised["error"]["detail"]["code"]),
                         ("worker_outcome_unknown", "oracle.transport_reset"))
        jobs.reconcile_job(replan, expected_version=raised["version"])
        self.assertEqual(
            self.graph.head_of(idea_id).payload["status"], "queued")

    def test_missing_kind_after_schema_repair_requeues_and_can_plan_again(self):
        from agentos.oracle.transport import _project_schema_checked_reply
        policy_api.set_value("planning.auto_retry_attempts", 0, actor="test")
        transport = _ScriptedTransport([
            {"text": "first reply misses kind"},
            {"text": "repair reply also misses kind"},
            {"kind": "message", "text": "Schema probe passed", "mission": None},
            {"kind": "already_satisfied", "text": "Delivered", "mission": None},
        ])
        scripted_turn = transport.run_turn

        def checked_turn(**kwargs):
            turn = scripted_turn(**kwargs)
            _project_schema_checked_reply(
                turn.message, kwargs["schema"], thread_id=turn.thread_id)
            return turn

        service = self._service(transport)
        idea_id = service.queue_idea(
            "improve docs", self._digest_fixture_repo(), "sam")["id"]
        jobs = Jobs(service)
        self.addCleanup(jobs.close)
        with mock.patch.object(transport, "run_turn", side_effect=checked_turn) as run:
            job_id = jobs.submit(kind="plan_queued_idea", request={
                "idea_id": idea_id, "engine": "stub"})
            failed = self._wait(jobs, job_id, "error")
            self.assertEqual(failed["error"]["code"], "oracle.reply_schema_invalid")
            # Native jobs store the failure's structured detail, not its repr.
            detail = failed["error"]["detail"]["detail"]
            self.assertEqual(detail["field"], "$.kind")
            self.assertEqual(detail["reply_excerpt"],
                             '{"text": "repair reply also misses kind"}')
            self.assertIsNone(failed["result"])
            self.assertEqual(run.call_count, 2)
            self.assertEqual(run.call_args.kwargs["thread_id"], "thread-1")
            self.assertEqual(
                self.graph.head_of(idea_id).payload["status"], "queued")
            # Two schema failures disable this engine until a clean probe.
            service.planner.probe_planning_schema("stub")
            self.assertEqual(run.call_count, 3)
            # Native plans a queued Idea only inside a submitted job's attempt.
            view = self._wait(jobs, jobs.submit(kind="plan_queued_idea", request={
                "idea_id": idea_id, "engine": "stub"}), "done")["result"]
            self.assertEqual(run.call_count, 4)
            self.assertEqual(view["state"], "ALREADY_SATISFIED")

    def test_restart_reconciliation_releases_stale_claim_in_same_pass(self):
        """A crash mid-turn leaves a status='planning' head with a dead pid
        and a selected attempt stuck at 'running'; reconcile() marks that
        attempt 'error' on the next serve start and must release the claim in
        the same pass rather than depend solely on the separate lazy
        dead-pid heuristic (which a reused pid could defeat)."""
        service = self._service()
        raw = service.queue_idea(
            "improve docs", self._digest_fixture_repo(), "sam")
        idea_id = raw["id"]
        head = self.graph.head_of(idea_id)
        dead_pid = 999999
        planning = self.graph.put_node(
            "Idea", {**dict(head.payload), "status": "planning"},
            {"creator": "planner", "planning_pid": dead_pid,
             "planning_job": "job-crashed"})
        self.graph.put_edge(planning.id, head.id, "supersedes")
        jobs = Jobs(service)
        self.addCleanup(jobs.close)
        self._accept_claimed("job-crashed", idea_id)
        # The crashed worker's lease has run out: only the admin connection moves it into the past.
        self.admin.execute("UPDATE agentos.jobs SET lease_until=clock_timestamp()-interval '1 second' "
                           "WHERE workspace_id=%s AND id='job-crashed'", (self.scope.workspace,))

        jobs.reconcile()

        record = jobs.get("job-crashed")
        self.assertEqual(record["status"], "error")
        # Native restart fences the attempt; reconcile_job settles it and re-queues the Idea.
        self.assertEqual(record["error"]["code"], "worker_outcome_unknown")
        jobs.reconcile_job("job-crashed", expected_version=record["version"])
        self.assertEqual(jobs.get("job-crashed")["error"]["code"],
                         "planning.reconciled_without_proposal")
        self.assertEqual(
            self.graph.head_of(idea_id).payload["status"], "queued")
        # The next plan attempt is accepted without operator surgery.
        proposal_transport = _ScriptedTransport([{
            "kind": "already_satisfied", "text": "confirmed", "mission": None,
        }])
        service.transports["stub"] = proposal_transport
        # Native plans a queued Idea only inside a submitted job's attempt.
        view = self._wait(jobs, jobs.submit(kind="plan_queued_idea", request={
            "idea_id": idea_id, "engine": "stub"}), "done")["result"]
        self.assertEqual(view["state"], "ALREADY_SATISFIED")

    def test_retire_idea_exemption_does_not_weaken_guard_for_other_jobs(self):
        """The exemption is scoped to the settling job's own id: a live,
        healthy DIFFERENT job's claim on the same idea still refuses
        retirement, with or without an (irrelevant) exempt id supplied."""
        from agentos.storage.database import StorageError
        service = self._service()
        raw = service.queue_idea(
            "improve docs", self._digest_fixture_repo(), "sam")
        idea_id = raw["id"]
        self._accept_claimed("job-live", idea_id)
        with self.assertRaisesRegex(ServiceError, "idea.planning_active"):
            service.retire_idea(idea_id, "obsolete")
        # Native refuses an exempt id that is not the caller's own running planning attempt.
        with self.assertRaisesRegex(StorageError, "storage.planning_attempt_mismatch"):
            service.retire_idea(
                idea_id, "obsolete", planning_job_id="job-other")

    def test_service_guard_uses_selected_attempt_and_fails_closed(self):
        service = self._service()
        jobs = Jobs(service)
        self.addCleanup(jobs.close)

        settled = service.queue_idea(
            "settled selected attempt", self._digest_fixture_repo(), "sam")
        settled_job = jobs.submit(
            kind="plan_queued_idea",
            request={"idea_id": settled["id"], "engine": "stub"},
            launch=False,
        )
        store = self._job_store()
        claim = store.claim(self.scope, self.project, settled_job, expected_version=0)
        store.finish(self.scope, self.project, settled_job, claim["token"],
                     result={"state": "PLANNING"})

        corrupt = service.queue_idea(
            "missing selected attempt",
            (Path(self.tmp.name) / "digest-fixture").as_posix(), "sam")
        corrupt_job = jobs.submit(
            kind="plan_queued_idea",
            request={"idea_id": corrupt["id"], "engine": "stub"},
            launch=False,
        )
        # Native storage refuses both states, so one admin transaction past its deferred keys writes them.
        with self.admin.transaction():
            self.admin.execute("SET LOCAL session_replication_role=replica")
            self.admin.execute(
                "INSERT INTO agentos.job_attempts(workspace_id,job_id,project_id,attempt,status) "
                "VALUES(%s,%s,%s,2,'running')", (self.scope.workspace, settled_job, self.project))
            self.admin.execute("UPDATE agentos.jobs SET current_attempt=2 WHERE workspace_id=%s AND id=%s",
                               (self.scope.workspace, corrupt_job))
        retired = service.retire_idea(settled["id"], "selected is settled")
        self.assertEqual(retired["payload"]["status"], "retired")

        with self.assertRaisesRegex(ServiceError, "idea.planning_active"):
            service.retire_idea(corrupt["id"], "must fail closed")


class PlanningReconciliationSettlementTest(NativeGraphCase):
    """A fenced planning job settles to a retryable or dismissable outcome
    for every interruption point; a partial publication is rolled back or
    completed, never left blocking both retry and dismiss."""

    JOB = "job-fenced"
    tearDown = PlanningClaimLifecycleTest.tearDown
    _digest_fixture_repo = PlanningClaimLifecycleTest._digest_fixture_repo
    _service = PlanningClaimLifecycleTest._service
    _job_store = PlanningClaimLifecycleTest._job_store

    def setUp(self):
        PlanningClaimLifecycleTest.setUp(self)
        self.service = self._service()
        self.idea_id = self.service.queue_idea(
            "improve docs", self._digest_fixture_repo(), "sam")["id"]
        self.job = {"id": self.JOB, "kind": "plan_queued_idea",
                    "association_type": "idea", "association_id": self.idea_id}

    def _claim(self, job_id=JOB):
        head = self.graph.head_of(self.idea_id)
        planning = self.graph.put_node(
            "Idea", {**dict(head.payload), "status": "planning"},
            {"creator": "planner", "planning_job": job_id})
        self.graph.put_edge(planning.id, head.id, "supersedes")
        return planning

    def _conversation(self, job_id=JOB, text="partial reasoning"):
        node = self.graph.put_node(
            "Conversation", {"turns": [{"role": "oracle", "text": text}]},
            {"creator": "planner", **({"planning_job": job_id} if job_id else {})})
        self.graph.put_edge(node.id, self.idea_id, "derived_from")
        return node

    def _mission(self):
        repository = self.graph.require(self.idea_id).payload["repository_root"]
        return self.graph.put_node(
            "Mission", {"goal": "orphan", "repository": {
                "root": repository, "base_commit": git(repository, "rev-parse", "HEAD")}},
            {"creator": "planner", "planning_job": self.JOB})

    def _settle(self, continuation=None):
        from agentos.storage.planning_reconciliation import settle
        return settle(self.service, self.job, actor="operator",
                      continuation=continuation)

    def _assert_eligible(self, error):
        """The settled job passes the existing retry or dismiss check."""
        from agentos.oracle.jobs import PERMANENTLY_INVALID_ERRORS
        from agentos.storage.job_service import retry_service_job
        jobs = Jobs(self.service)
        self.addCleanup(jobs.close)
        store = self._job_store()
        store.accept(self.scope, self.project, job_id=self.JOB, kind="plan_queued_idea", request={
            "idea_id": self.idea_id, "engine": "stub", "actor": str(self.graph.scope.principal)})
        claim = store.claim(self.scope, self.project, self.JOB, expected_version=0)
        store.finish(self.scope, self.project, self.JOB, claim["token"], error_code=error)
        if error in PERMANENTLY_INVALID_ERRORS:
            self.assertEqual(jobs.dismiss(self.JOB)[0], "dismissed")
        else:
            retried = retry_service_job(self.service, jobs, self.JOB)
            self.assertEqual((retried["attempt"], retried["status"]),
                             (2, "queued"))

    def _assert_rolled_back(self, conversation):
        superseding = [node for _, node in self.graph.neighbors(
            conversation.id, edge_type="supersedes", direction="in")]
        self.assertEqual(len(superseding), 1)
        failed = superseding[0]
        self.assertEqual(failed.type, "Conversation")
        self.assertEqual(failed.payload["status"], "failed")
        self.assertEqual(failed.payload["planning_failure"]["code"],
                         "planning.reconciled_without_proposal")
        self.assertEqual(failed.provenance["planning_job"], self.JOB)

    def _assert_retryable(self, error):
        from agentos.oracle.jobs import PERMANENTLY_INVALID_ERRORS
        self.assertEqual(error, "planning.reconciled_without_proposal")
        self.assertNotEqual(error, "worker_outcome_unknown")
        self.assertNotIn(error, PERMANENTLY_INVALID_ERRORS)

    def _missions(self):
        return [node.id for node in self.graph.iter_type("Mission")]

    def test_interrupted_before_publish_requeues_idea(self):
        self._claim()
        result, error, evidence = self._settle()
        self.assertIsNone(result)
        self._assert_retryable(error)
        self.assertEqual(evidence["disposition"], "fenced_without_proposal")
        self.assertEqual(evidence["rolled_back_conversation_ids"], [])
        self.assertEqual(evidence["rolled_back_mission_ids"], [])
        self.assertTrue(evidence["idea_requeued"])
        self.assertEqual(
            self.graph.head_of(self.idea_id).payload["status"], "queued")
        self._assert_eligible(error)

    def test_interrupted_after_conversation_write_rolls_back(self):
        self._claim()
        conversation = self._conversation()
        result, error, evidence = self._settle()
        self.assertIsNone(result)
        self._assert_retryable(error)
        self.assertEqual(evidence["disposition"],
                         "partial_publication_rolled_back")
        self.assertEqual(evidence["rolled_back_conversation_ids"],
                         [conversation.id])
        self.assertTrue(evidence["idea_requeued"])
        self._assert_rolled_back(conversation)
        self.assertEqual(
            self.graph.head_of(self.idea_id).payload["status"], "queued")
        self.assertIsNone(self.service.planner.completed_job(self.JOB))
        self._assert_eligible(error)

    def test_interrupted_amendment_continuation_rolls_back(self):
        """An amendment reply's Conversation head without its completed
        continuation is rolled back instead of refusing settlement."""
        from agentos.storage.planning_reconciliation import (
            _amendment_continuation)
        self._claim()
        conversation = self._conversation()
        result, error, evidence = self._settle(
            continuation=lambda head: _amendment_continuation(
                self.graph, self.job, {"expected_conversation_id": head.id},
                head, None, set(), None))
        self.assertIsNone(result)
        self._assert_retryable(error)
        self.assertEqual(evidence["disposition"],
                         "partial_publication_rolled_back")
        self.assertEqual(evidence["rolled_back_conversation_ids"],
                         [conversation.id])
        self.assertTrue(evidence["idea_requeued"])
        self._assert_rolled_back(conversation)
        self.assertEqual(
            self.graph.head_of(self.idea_id).payload["status"], "queued")
        self._assert_eligible(error)

    def test_continuation_principal_mismatch_stays_a_refusal(self):
        from agentos.storage.database import StorageError

        def continuation(head):
            raise StorageError(
                "storage.planning_publication_principal_mismatch")
        self._claim()
        conversation = self._conversation()
        with self.assertRaisesRegex(StorageError, "principal_mismatch"):
            self._settle(continuation=continuation)
        self.assertEqual(self.graph.head_of(conversation.id).id,
                         conversation.id)

    def test_produced_continuation_mismatch_stays_a_refusal(self):
        from agentos.planning_amendments import CONTINUATION_KIND
        from agentos.storage.database import StorageError
        from agentos.storage.planning_reconciliation import (
            _amendment_continuation)
        self._claim()
        conversation = self._conversation()
        event = self.graph.put_node(
            "Event", {"kind": CONTINUATION_KIND}, {"creator": "planner"})
        self.graph.put_edge(conversation.id, event.id, "produced")
        with self.assertRaisesRegex(StorageError, "partial_publication"):
            self._settle(continuation=lambda head: _amendment_continuation(
                self.graph, self.job, {"expected_conversation_id": head.id},
                head, None, set(), None))
        self.assertEqual(self.graph.head_of(conversation.id).id,
                         conversation.id)

    def test_interrupted_after_mission_write_releases_its_claim(self):
        """A Mission the job wrote without an adopted row is rolled back with
        the current Conversation proposing it, so it holds no claim."""
        self._claim()
        conversation = self._conversation(job_id=None)
        mission = self._mission()
        self.graph.put_edge(conversation.id, mission.id, "proposes")
        _, lifecycle = self.service.idea_queue.resolve_lifecycle(self.idea_id)
        self.assertTrue(
            self.service.idea_queue.has_live_mission_claim(lifecycle))
        result, error, evidence = self._settle()
        self.assertIsNone(result)
        self._assert_retryable(error)
        self.assertEqual(evidence["disposition"],
                         "partial_publication_rolled_back")
        self.assertEqual(evidence["rolled_back_mission_ids"], [mission.id])
        self.assertEqual(evidence["rolled_back_conversation_ids"],
                         [conversation.id])
        self.assertTrue(evidence["idea_requeued"])
        self._assert_rolled_back(conversation)
        _, lifecycle = self.service.idea_queue.resolve_lifecycle(self.idea_id)
        self.assertFalse(
            self.service.idea_queue.has_live_mission_claim(lifecycle))
        self.assertEqual(
            self.graph.head_of(self.idea_id).payload["status"], "queued")
        self.assertEqual(self.graph.mission_rows(
            mission_id=mission.id, tolerate_missing=True), [])
        self._assert_eligible(error)

    def test_interrupted_after_orphan_mission_write_rolls_back(self):
        self._claim()
        conversation = self._conversation()
        mission = self._mission()
        result, error, evidence = self._settle()
        self.assertIsNone(result)
        self._assert_retryable(error)
        self.assertEqual(evidence["disposition"],
                         "partial_publication_rolled_back")
        self.assertEqual(evidence["rolled_back_mission_ids"], [mission.id])
        self.assertEqual(evidence["rolled_back_conversation_ids"],
                         [conversation.id])
        self._assert_rolled_back(conversation)
        self.assertEqual(
            self.graph.head_of(self.idea_id).payload["status"], "queued")
        self.assertEqual(self.graph.mission_rows(
            mission_id=mission.id, tolerate_missing=True), [])
        self._assert_eligible(error)

    def test_interrupted_after_adopted_mission_write_recovers(self):
        from agentos.mission import mission_digest
        self._claim()
        conversation = self._conversation()
        mission = self._mission()
        decision = self.graph.put_node("Decision", {
            "kind": "mission_approval", "options": ["approve", "reject"],
            "mission_digest": mission_digest(dict(mission.payload)),
            "base_commit": mission.payload["repository"]["base_commit"]}, {"creator": "planner"})
        self.graph.put_edge(decision.id, mission.id, "decides")
        # The adoption committed. Native adoption needs the proposes edge it writes the mission row for.
        self.graph.put_edge(conversation.id, mission.id, "proposes")
        self.graph.absorb_planner_view(self.graph.conversation_root(conversation.id), {
            "conversation_id": conversation.id, "mission_id": mission.id,
            "decision_id": decision.id}, None)
        before = self._missions()
        result, error, evidence = self._settle()
        self.assertIsNone(error)
        self.assertEqual(evidence["disposition"], "publication_recovered")
        self.assertEqual(result["mission_id"], mission.id)
        self.assertEqual(result["conversation_id"], conversation.id)
        self.assertEqual(result["mission_digest"],
                         mission_digest(dict(mission.payload)))
        self.assertNotIn("reconciliation", result)
        self.assertEqual(self._missions(), before)
        self.assertEqual(
            self.graph.head_of(self.idea_id).payload["status"], "planning")
        self.assertFalse(any(
            node.type == "Conversation" for _, node in self.graph.neighbors(
                conversation.id, edge_type="supersedes", direction="in")))

    def test_proposed_mission_recovers_through_adoption(self):
        self._claim()
        conversation = self._conversation()
        mission = self._mission()
        self.graph.put_edge(conversation.id, mission.id, "proposes")
        before = self._missions()
        result, error, evidence = self._settle()
        self.assertIsNone(error)
        self.assertEqual(evidence["disposition"], "publication_recovered")
        self.assertEqual(result["state"], "SPEC_READY")
        self.assertEqual(result["mission_id"], mission.id)
        self.assertEqual(self._missions(), before)
        self.assertEqual(self.graph.mission_rows(
            mission_id=mission.id)[0]["state"], "SPEC_READY")

    def _assert_refused_adoption(self, code):
        from agentos.mission import mission_digest
        from agentos.storage.database import StorageError
        from agentos.storage.planning_reconciliation import roll_back_refused_adoption
        conversation, mission = self._conversation(), self._mission()
        self.graph.put_edge(conversation.id, mission.id, "proposes")
        decisions = [self.graph.put_node("Decision", {"kind": kind}, {"creator": "planner"})
                     for kind in ("approve", "clarify", "answered")]
        for decision in decisions:
            self.graph.put_edge(decision.id, mission.id, "decides")
        retained = self.graph.put_node("Answer", {"choice": "decline"}, {"creator": "owner"})
        self.graph.put_edge(retained.id, decisions[-1].id, "answers")
        view = {"conversation_id": conversation.id, "mission_id": mission.id,
                "mission_digest": mission_digest(dict(mission.payload))}
        refusal = StorageError(code)
        with mock.patch.object(self.service.planner, "completed_job", return_value=view), \
                mock.patch.object(self.graph, "absorb_planner_view", side_effect=refusal):
            result, error, evidence = self._settle()
        self.assertIsNone(result)
        self.assertEqual(error, code)
        self.assertEqual(evidence, {"disposition": "refused_adoption_rolled_back",
            "rolled_back_conversation_ids": [conversation.id], "rolled_back_mission_ids": [mission.id],
            "idea_requeued": False})
        failed = self.graph.head_of(conversation.id)
        self.assertEqual(failed.payload["status"], "failed")
        self.assertEqual(failed.payload["planning_failure"]["code"], code)
        self.assertEqual(failed.provenance["creator"], "operator")
        self.assertEqual(failed.provenance["planning_job"], self.JOB)
        for decision in decisions[:-1]:
            answers = self.graph.neighbors(decision.id, edge_type="answers", direction="in")
            self.assertEqual(len(answers), 1)
            self.assertEqual(answers[0][1].payload["choice"], "withdrawn")
            self.assertIn(code, answers[0][1].payload["reason"])
        self.assertEqual([node.id for _, node in self.graph.neighbors(
            decisions[-1].id, edge_type="answers", direction="in")], [retained.id])
        before = {kind: len(list(self.graph.iter_type(kind))) for kind in ("Conversation", "Answer")}
        self.assertEqual(roll_back_refused_adoption(self.graph, view, code, actor="operator"), evidence)
        self.assertEqual({kind: len(list(self.graph.iter_type(kind))) for kind in before}, before)

    def test_stale_adoption_withdraws_all_unanswered_decisions_idempotently(self):
        self._assert_refused_adoption("storage.planning_view_stale")

    def test_conflicting_adoption_withdraws_all_unanswered_decisions_idempotently(self):
        self._assert_refused_adoption("storage.planning_view_conflict")

    def test_idea_claimed_by_other_job_is_untouched_and_dismissable(self):
        from agentos.oracle.jobs import PERMANENTLY_INVALID_ERRORS
        other = self._claim("job-other")
        conversation = self._conversation()
        result, error, evidence = self._settle()
        self.assertIsNone(result)
        self.assertEqual(error, "queued_idea.already_planned")
        self.assertIn(error, PERMANENTLY_INVALID_ERRORS)
        self.assertEqual(evidence["disposition"],
                         "partial_publication_rolled_back")
        self.assertFalse(evidence["idea_requeued"])
        self._assert_rolled_back(conversation)
        self.assertEqual(self.graph.head_of(self.idea_id).id, other.id)
        self._assert_eligible(error)

    def test_idea_with_live_mission_claim_is_untouched(self):
        from agentos.oracle.jobs import PERMANENTLY_INVALID_ERRORS
        self._conversation(job_id=None)
        head = self.graph.head_of(self.idea_id)
        result, error, evidence = self._settle()
        self.assertIsNone(result)
        self.assertEqual(error, "queued_idea.already_planned")
        self.assertIn(error, PERMANENTLY_INVALID_ERRORS)
        self.assertEqual(evidence["disposition"], "fenced_without_proposal")
        self.assertFalse(evidence["idea_requeued"])
        self.assertEqual(self.graph.head_of(self.idea_id).id, head.id)


class _Restarted(BaseException):
    """The process stopped here: nothing after it ran and no outcome was stored."""


class PlanningRestartRecoveryTest(NativeGraphCase):
    """Startup reconciliation settles a planning attempt a restart fenced
    before its worker entered the handler, and queues its one automatic
    retry. Every attempt whose history does not prove that keeps manual
    recovery: nothing settles it and nothing retries it."""

    tearDown = PlanningClaimLifecycleTest.tearDown
    _digest_fixture_repo = PlanningClaimLifecycleTest._digest_fixture_repo
    _service = PlanningClaimLifecycleTest._service
    _job_store = PlanningClaimLifecycleTest._job_store

    def setUp(self):
        PlanningClaimLifecycleTest.setUp(self)
        self.service = self._service()
        self.repository = self._digest_fixture_repo()
        self.idea_id = self.service.queue_idea("improve docs", self.repository, "sam")["id"]
        self.jobs = Jobs(self.service)
        self.addCleanup(self.jobs.close)

    def _idea(self, text):
        return self.service.queue_idea(text, self.repository, "sam")["id"]

    def _launched(self, job_id=None, idea_id=None):
        """A plan_queued_idea attempt claimed by the normal launch; its worker never runs."""
        job_id = job_id or self.jobs.submit(kind="plan_queued_idea", request={
            "idea_id": idea_id or self.idea_id, "engine": "stub"}, launch=False)
        with mock.patch.object(self.jobs, "_run") as run:
            self.jobs.launch(job_id)
            for worker in list(self.jobs._workers):
                worker.join()
                self.jobs._workers.discard(worker)
        return job_id, run.call_args.args[1]

    def _claim_idea(self, idea_id, job_id):
        head = self.graph.head_of(idea_id)
        planning = self.graph.put_node("Idea", {**dict(head.payload), "status": "planning"},
                                       {"creator": "planner", "planning_job": job_id})
        self.graph.put_edge(planning.id, head.id, "supersedes")
        return planning

    def _fence(self, job_id):
        # The restarted worker's lease has run out: only the admin connection moves it into the past.
        self.admin.execute("UPDATE agentos.jobs SET lease_until=clock_timestamp()-interval '1 second' "
                           "WHERE workspace_id=%s AND id=%s", (self.scope.workspace, job_id))

    def _reconcile(self, jobs=None):
        """One startup reconciliation pass; returns the normal dispatch it asked for."""
        jobs = jobs or self.jobs
        with mock.patch.object(jobs, "launch") as launch, mock.patch.object(jobs, "_settle_stranded"):
            jobs.reconcile()
        return launch

    def _assert_manual(self, job_id, attempt=1):
        job = self.jobs.get(job_id)
        self.assertEqual((job["status"], job["attempt"], job["error"]["code"]),
                         ("error", attempt, "worker_outcome_unknown"))
        self.assertTrue(job["reconciliation_required"])
        self.assertEqual(len(job["attempts"]), attempt)
        return job

    def _assert_recovered(self, job_id, original=1):
        from agentos.storage.planning_reconciliation import RESTART_RECOVERY, SETTLED_REASON
        job = self.jobs.get(job_id)
        self.assertEqual((job["status"], job["attempt"]), ("queued", original + 2))
        settlement, retry = job["attempts"][original:original + 2]
        self.assertEqual((settlement["error"]["code"], settlement["retry_kind"], settlement["retry_reason"]),
                         ("planning.reconciled_without_proposal", "auto", SETTLED_REASON.format(original)))
        evidence = settlement["error"]["detail"]
        self.assertEqual((evidence["disposition"], evidence["previous_attempt"], evidence["provider_called"],
                          evidence["provider_outcome"], evidence["work_launched"]),
                         ("fenced_without_proposal", original, False, "not_called", False))
        self.assertEqual((evidence["automatic_recovery"]["reason"],
                          evidence["automatic_recovery"]["original_attempt"]), (RESTART_RECOVERY, original))
        self.assertEqual((retry["status"], retry["retry_kind"], retry["retry_reason"], retry["retry_actor"]),
                         ("queued", "auto", f"restart recovery: retry of attempt {original}",
                          str(self.scope.principal)))
        return job

    def test_a_claim_fenced_before_dispatch_is_settled_and_queued_once(self):
        job_id, claimed = self._launched()
        self.assertTrue(claimed["dispatch_guarded"])
        own = self._claim_idea(self.idea_id, job_id)
        other_idea = self._idea("other docs")
        other = self._claim_idea(other_idea, "job-elsewhere")
        self._fence(job_id)

        launch = self._reconcile()

        job = self._assert_recovered(job_id)
        self.assertTrue(job["attempts"][1]["error"]["detail"]["idea_requeued"])
        # The retry goes through the normal dispatch of queued work.
        launch.assert_called_once_with(job_id)
        head = self.graph.head_of(self.idea_id)
        self.assertEqual((head.payload["status"], head.provenance["reconciled_planning_job"]), ("queued", job_id))
        self.assertEqual(self.graph.require(own.id).payload["status"], "planning")
        self.assertEqual(self.graph.head_of(other_idea).id, other.id)
        # Repeated passes find nothing more to do.
        for _ in range(2):
            self._reconcile()
        self.assertEqual(self.jobs.get(job_id)["version"], job["version"])

    def test_a_worker_stopped_at_its_dispatch_boundary_is_recovered(self):
        handler = mock.Mock()
        job_id, claimed = self._launched()
        with mock.patch.dict(self.jobs.worker.handlers, {"plan_queued_idea": handler}), \
                mock.patch.object(type(self.jobs.worker), "_dispatch", side_effect=_Restarted), \
                self.assertRaises(_Restarted):
            self.jobs.worker.run_claimed(job_id, claimed)
        handler.assert_not_called()
        self.assertEqual(self.jobs.get(job_id)["status"], "running")
        self._fence(job_id)
        self._reconcile()
        self._assert_recovered(job_id)

    def test_an_attempt_that_entered_its_handler_keeps_manual_recovery(self):
        entered = []

        def handler(graph, request, job_id, stream):
            entered.append(job_id)  # a provider may be called from here on
            raise _Restarted()
        job_id, claimed = self._launched()
        self._claim_idea(self.idea_id, job_id)
        with mock.patch.dict(self.jobs.worker.handlers, {"plan_queued_idea": handler}), \
                self.assertRaises(_Restarted):
            self.jobs.worker.run_claimed(job_id, claimed)
        self.assertEqual(entered, [job_id])
        self._fence(job_id)
        self._reconcile()
        job = self._assert_manual(job_id)
        self.assertEqual(self.graph.head_of(self.idea_id).payload["status"], "planning")
        # Manual recovery is unchanged: it settles, infers nothing and retries nothing.
        settled = self.jobs.reconcile_job(job_id, expected_version=job["version"])
        self.assertEqual((settled["disposition"], settled["provider_outcome"]),
                         ("fenced_without_proposal", "not_inferred"))
        self.assertNotIn("automatic_recovery", settled)
        self._reconcile()
        job = self.jobs.get(job_id)
        self.assertEqual((job["status"], job["attempt"], job["retry_kind"]), ("error", 2, "manual"))

    def test_unproven_published_and_ineligible_attempts_keep_manual_recovery(self):
        from agentos.storage.recovery import fence_project
        # Unguarded: a claim no dispatch guard records (an older worker) is unknown.
        store = self._job_store()
        unguarded = self.jobs.submit(kind="plan_queued_idea", request={
            "idea_id": self.idea_id, "engine": "stub"}, launch=False)
        store.claim(self.scope, self.project, unguarded, expected_version=0)
        self._fence(unguarded)
        # Partially published: a guarded claim whose job wrote a Conversation.
        published, _ = self._launched(idea_id=self._idea("published docs"))
        conversation = self.graph.put_node("Conversation", {"turns": [{"role": "oracle", "text": "partial"}]},
                                           {"creator": "planner", "planning_job": published})
        self._fence(published)
        # Authority: the Idea is claimed by another job.
        other_idea = self._idea("claimed docs")
        claimed_elsewhere, _ = self._launched(idea_id=other_idea)
        elsewhere = self._claim_idea(other_idea, "job-elsewhere")
        self._fence(claimed_elsewhere)
        # A worker that stored an unknown outcome itself, not a restart fence.
        reported, reported_claim = self._launched(idea_id=self._idea("reported docs"))
        store.finish(self.scope, self.project, reported, reported_claim["token"],
                     error_code="worker_outcome_unknown", error_detail={"code": "planning.worker_start_failed"})

        from agentos.storage import planning_reconciliation
        with mock.patch.object(planning_reconciliation, "reconcile", wraps=planning_reconciliation.reconcile) as settle:
            self._reconcile()
        # A read-only precheck refuses each one: no settlement transaction is even attempted.
        settle.assert_not_called()
        # Racing past the precheck, the settlement refuses under the writer lock and writes nothing.
        from agentos.storage.database import StorageError
        for job_id in (unguarded, published, claimed_elsewhere, reported):
            with self.subTest(job_id=job_id), self.assertRaisesRegex(StorageError, planning_reconciliation.INELIGIBLE):
                planning_reconciliation.reconcile(self.jobs, job_id, expected_version=self.jobs.get(job_id)["version"],
                                                  restart_recovery=True)

        for job_id in (unguarded, published, claimed_elsewhere, reported):
            with self.subTest(job_id=job_id):
                self._assert_manual(job_id)
        self.assertEqual(self.graph.head_of(conversation.id).id, conversation.id)
        self.assertEqual(self.graph.head_of(other_idea).id, elsewhere.id)
        # A restore fence: the attempt may have run after the backup was taken.
        restored, _ = self._launched(idea_id=self._idea("restored docs"))
        fence_project(self.database, self.scope, self.project, reason="restore fixture")
        self._reconcile()
        self._assert_manual(restored)

    def test_concurrent_passes_queue_one_retry_and_a_manual_settlement_wins(self):
        import threading
        from concurrent.futures import ThreadPoolExecutor
        from agentos.storage.planning_reconciliation import recover_restart_fenced
        job_id, _ = self._launched()
        manual, _ = self._launched(idea_id=self._idea("manual docs"))
        for identity in (job_id, manual):
            self._fence(identity)
        self.jobs.store.expire(self.scope, self.project)
        version = self.jobs.get(manual)["version"]
        self.jobs.reconcile_job(manual, expected_version=version)
        barrier = threading.Barrier(3)

        def recover(_):
            barrier.wait()
            return recover_restart_fenced(self.jobs)
        with ThreadPoolExecutor(3) as pool:
            results = list(pool.map(recover, range(3)))
        self.assertEqual([row["job_id"] for result in results for row in result], [job_id])
        self._assert_recovered(job_id)
        self.assertEqual(len(self.jobs.get(job_id)["attempts"]), 3)
        # A manual settlement took this attempt first; recovery queues nothing for it.
        job = self.jobs.get(manual)
        self.assertEqual((job["status"], job["attempt"], job["retry_kind"], job["version"]),
                         ("error", 2, "manual", version + 1))

    def test_a_restart_between_settlement_and_retry_queues_the_retry_once(self):
        from agentos.storage.service_jobs import ServiceJobs
        job_id, _ = self._launched()
        self._fence(job_id)
        with mock.patch.object(ServiceJobs, "retry", side_effect=_Restarted), self.assertRaises(_Restarted):
            self._reconcile()
        settled = self.jobs.get(job_id)
        self.assertEqual((settled["status"], settled["attempt"], settled["error"]["code"], settled["retry_kind"]),
                         ("error", 2, "planning.reconciled_without_proposal", "auto"))
        self.assertFalse(settled["reconciliation_required"])
        restarted = Jobs(self.service)
        self.addCleanup(restarted.close)
        self._reconcile(restarted).assert_called_once_with(job_id)
        job = self._assert_recovered(job_id)
        for jobs in (restarted, self.jobs):
            self._reconcile(jobs)
        self.assertEqual(self.jobs.get(job_id)["version"], job["version"])

    def test_the_recovery_allowance_is_spent_once_per_job(self):
        job_id, _ = self._launched()
        self._fence(job_id)
        self._reconcile()
        self._assert_recovered(job_id)
        # The automatic retry is fenced before dispatch too: it keeps manual recovery.
        self._launched(job_id)
        self._fence(job_id)
        self._reconcile()
        self._assert_manual(job_id, attempt=3)


class ClaudeOracleTransportAuthTest(unittest.TestCase):
    """The oracle transport must ride the same durable OAuth credential as
    the execution adapter (agentos/runner/claude.py), never ambient keychain
    auth alone, and must redact that credential from everything it captures."""

    def _transport(self, root):
        from agentos.oracle.transport import ClaudeOracleTransport
        return ClaudeOracleTransport(
            executable=Path("/tmp/fake/claude"), state_root_path=root)

    def _write_credential(self, root, token):
        credential = root / "claude-oauth-token"
        credential.write_text(token, encoding="utf-8")
        credential.chmod(0o600)

    def _result_stdout(self, message):
        import json as _json
        return "\n".join([
            _json.dumps({"type": "system", "subtype": "init",
                         "session_id": "sess-1"}),
            _json.dumps({"type": "result", "subtype": "success",
                         "is_error": False, "result": message,
                         "session_id": "sess-1"}),
        ])

    def test_spawn_env_carries_durable_token_when_file_present(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            token = "durable-oracle-token"
            self._write_credential(root, token)
            captured = {}

            def fake(argv, **kwargs):
                captured.update(kwargs)
                return self._result_stdout("ok"), 0, ""

            with mock.patch(
                    "agentos.oracle.transport._run_streaming", fake):
                turn = self._transport(root).run_turn(
                    prompt="plan", workdir=root)
            self.assertEqual(
                captured["extra_env"]["CLAUDE_CODE_OAUTH_TOKEN"], token)
            self.assertEqual(turn.message, "ok")

    def test_absent_token_falls_back_to_ambient_auth(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            captured = {}

            def fake(argv, **kwargs):
                captured.update(kwargs)
                return self._result_stdout("ok"), 0, ""

            with mock.patch(
                    "agentos.oracle.transport._run_streaming", fake):
                turn = self._transport(root).run_turn(
                    prompt="plan", workdir=root)
            env = captured["extra_env"]
            self.assertNotIn("CLAUDE_CODE_OAUTH_TOKEN", env)
            self.assertEqual(env["HOME"], Path.home().as_posix())
            self.assertEqual(turn.message, "ok")

    def test_token_never_appears_in_captured_turn_content(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            token = "do-not-capture-this"
            self._write_credential(root, token)
            stdout = self._result_stdout(f"accidental {token} echo")

            def fake(argv, **kwargs):
                return stdout, 0, f"stderr leak {token}"

            transport = self._transport(root)
            with mock.patch(
                    "agentos.oracle.transport._run_streaming", fake):
                turn = transport.run_turn(prompt="plan", workdir=root)
            self.assertNotIn(token, turn.message)
            self.assertNotIn(token, turn.raw_stdout)
            self.assertIn("<redacted>", turn.message)

    def test_token_never_appears_in_stream_file(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            token = "stream-file-secret"
            self._write_credential(root, token)
            stream_path = root / "oracle-streams" / "turn.jsonl"
            stdout = self._result_stdout(f"echo {token}")

            def fake(argv, **kwargs):
                # Emulate _run_streaming's tee: raw child stdout lands in the
                # stream file before the transport can redact it.
                path = kwargs["stream_path"]
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(stdout, encoding="utf-8")
                return stdout, 0, ""

            with mock.patch(
                    "agentos.oracle.transport._run_streaming", fake):
                self._transport(root).run_turn(
                    prompt="plan", workdir=root, stream_path=stream_path)
            self.assertNotIn(token, stream_path.read_text(encoding="utf-8"))

    def _fake_claude(self, root, payload):
        """A stand-in claude binary emitting a fixed stream-json payload."""
        import sys
        script = root / "fake-claude"
        script.write_text(
            f"#!{sys.executable}\n"
            "import sys\n"
            f"sys.stdout.write({payload!r})\n",
            encoding="utf-8")
        script.chmod(0o755)
        return script

    def test_stale_error_in_stream_file_does_not_fail_successful_turn(self):
        """A retry's stream file already holds a fossil is_error result from
        an earlier failed attempt; the fresh clean verdict must still win
        (observed 2026-08-03 discarding approving reviews)."""
        import json as _json
        from agentos.oracle.transport import ClaudeOracleTransport
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            stream_path = root / "review-56d0bbcf0422-01-claude.jsonl"
            stale = _json.dumps({
                "type": "result", "subtype": "error", "is_error": True,
                "result": "Not logged in"}) + "\n"
            stream_path.write_text(stale, encoding="utf-8")
            payload = self._result_stdout('{"approve": true}') + "\n"
            transport = ClaudeOracleTransport(
                executable=self._fake_claude(root, payload),
                state_root_path=root)
            turn = transport.run_turn(
                prompt="review", workdir=root, stream_path=stream_path)
            self.assertEqual(turn.message, '{"approve": true}')
            self.assertEqual(turn.raw_stdout, payload)
            # Live-tail append behavior: history kept, file only grows.
            self.assertEqual(
                stream_path.read_text(encoding="utf-8"), stale + payload)

    def test_redaction_rewrite_preserves_prior_stream_history(self):
        """The claude redaction pass rewrites only this run's segment; prior
        file bytes stay untouched and never gain a redacted duplicate."""
        from agentos.oracle.transport import ClaudeOracleTransport
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            token = "stream-history-secret"
            self._write_credential(root, token)
            stream_path = root / "review-56d0bbcf0422-02-claude.jsonl"
            prior = '{"type": "result", "is_error": true, "result": "Not logged in"}\n'
            stream_path.write_text(prior, encoding="utf-8")
            payload = self._result_stdout(f"echo {token}") + "\n"
            transport = ClaudeOracleTransport(
                executable=self._fake_claude(root, payload),
                state_root_path=root)
            turn = transport.run_turn(
                prompt="review", workdir=root, stream_path=stream_path)
            text = stream_path.read_text(encoding="utf-8")
            self.assertEqual(
                text, prior + payload.replace(token, "<redacted>"))
            self.assertNotIn(token, text)
            self.assertEqual(turn.message, "echo <redacted>")


if __name__ == "__main__":
    unittest.main()


def _composable_mission(repository):
    return {
        "goal": "same", "outcome": "done", "repository": repository,
        "writable_paths": ["src/a.py"], "included_scope": ["src/a.py: change"],
        "excluded_scope": ["docs"], "success_criteria": ["a passes"],
        "verification_commands": [["python3", "-m", "unittest", "tests.a"]],
    }
