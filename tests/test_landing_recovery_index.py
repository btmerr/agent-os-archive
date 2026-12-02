"""Landing recovery probes acceptance only for current unknown-outcome land jobs.

The raw fixture grows attempts and acceptance history together, without provider
effects. EXPLAIN ANALYZE runs as the scoped runtime role with normal budgets and
planner settings. Reconciliation is observed at the existing domain boundary;
the unchanged brain landing native lane proves its delivery effects.
"""

from time import monotonic
from types import SimpleNamespace
from unittest import mock

from agentos.storage import landing_continuation, landing_jobs, schema
from tests.native_case import NativeCase


def plan_nodes(plan):
    yield plan
    for child in plan.get('Plans', ()):
        yield from plan_nodes(child)


class LandingRecoveryIndexTest(NativeCase):
    def seed(self, first, last, *, status='error', code='unrelated', kind='land',
             principal=None, project=None):
        """Bulk rows obey the real selected-attempt and journal foreign keys."""
        workspace = self.scope.workspace
        project = project or self.project
        principal = principal or self.scope.principal
        with self.admin.transaction():
            base = self.admin.execute('SELECT coalesce(max(position),0) FROM agentos.journal '
                                      'WHERE workspace_id=%s', (workspace,)).fetchone()[0]
            self.admin.execute("INSERT INTO agentos.journal(workspace_id,position,id,project_id,principal_id,"
                "stream,version,kind,body,hash) SELECT %s,%s+n-%s+1,gen_random_uuid(),%s,%s,"
                "'job:recovery-'||lpad(n::text,6,'0'),0,'job.accepted',''::bytea,'' "
                "FROM generate_series(%s::int,%s::int) n", (workspace, base, first, project, principal, first, last))
            self.admin.execute("INSERT INTO agentos.jobs(workspace_id,project_id,id,kind,request_ref,meta,"
                "version,current_attempt,source_position,accepted_at) SELECT %s,%s,"
                "'recovery-'||lpad(n::text,6,'0'),%s,'{}','{}',n,1,%s+n-%s+1,'2026-01-01'::timestamptz "
                "FROM generate_series(%s::int,%s::int) n", (workspace, project, kind, base, first, first, last))
            self.admin.execute("INSERT INTO agentos.job_attempts(workspace_id,project_id,job_id,attempt,status,"
                "error_code) SELECT %s,%s,'recovery-'||lpad(n::text,6,'0'),1,%s,%s "
                "FROM generate_series(%s::int,%s::int) n", (workspace, project, status, code, first, last))

    def explain(self):
        with self.database.read_snapshot(self.scope) as conn:
            rows = conn.execute(landing_continuation.RECOVERY_QUERY,
                (self.scope.workspace, self.project, self.scope.principal)).fetchall()
            result = conn.execute('EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) ' +
                landing_continuation.RECOVERY_QUERY,
                (self.scope.workspace, self.project, self.scope.principal)).fetchone()
        return rows, list(plan_nodes(result['QUERY PLAN'][0]['Plan']))

    def recover_calls(self):
        jobs = SimpleNamespace(graph=self.graph)
        with mock.patch.object(landing_jobs, 'reconcile') as reconcile:
            started = monotonic()
            landing_continuation.recover(jobs)
            elapsed = monotonic() - started
        return jobs, reconcile.call_args_list, elapsed

    def test_recovery_cost_stays_bounded_at_two_and_twenty_thousand_unrelated_jobs(self):
        self.seed(1, 3, code='worker_outcome_unknown')
        expected = [{'id': f'recovery-{number:06d}', 'version': number} for number in (1, 2, 3)]
        for first, last in ((4, 2003), (2004, 20003)):
            self.seed(first, last)
            # Both stale statistics and fresh statistics must use the partial index.
            for analyzed in (False, True):
                with self.subTest(unrelated=last - 3, analyzed=analyzed):
                    if analyzed:
                        for table in ('jobs', 'job_attempts', 'journal'):
                            self.admin.execute('ANALYZE agentos.' + table)
                    rows, nodes = self.explain()
                    self.assertEqual(rows, expected)
                    self.assertTrue(any(node.get('Index Name') == 'attempts_unknown_outcome'
                                        for node in nodes), nodes)
                    scans = [node for node in nodes if node.get('Relation Name') in ('job_attempts', 'journal')]
                    self.assertTrue(scans)
                    self.assertFalse(any(node['Node Type'] == 'Seq Scan' for node in scans), scans)
                    journal = [node for node in scans if node['Relation Name'] == 'journal']
                    self.assertEqual(len(journal), 1, journal)
                    self.assertEqual(journal[0]['Actual Loops'], 3, journal)
                    self.assertEqual(journal[0]['Actual Rows'], 1, journal)
                    jobs, calls, elapsed = self.recover_calls()
                    self.assertEqual(calls, [mock.call(jobs, row['id'], expected_version=row['version'],
                                                       automatic=True) for row in expected])
                    with self.database.read_snapshot(self.scope) as conn:
                        timeout = conn.execute("SELECT extract(epoch FROM current_setting("
                            "'statement_timeout')::interval) AS seconds").fetchone()['seconds']
                    self.assertGreater(timeout, 0)
                    self.assertLess(elapsed, float(timeout) / 10)

    def test_queued_job_lookup_probes_the_journal_once_per_queued_job(self):
        from agentos.storage import service_jobs
        self.seed(1, 3, status='queued', code=None)
        self.seed(4, 4, status='queued', code=None, principal=self.reader)
        self.seed(5, 20004, status='done', code=None)
        args = (self.scope.workspace, self.project, list(service_jobs.KINDS), self.scope.principal)
        for analyzed in (False, True):
            with self.subTest(analyzed=analyzed):
                if analyzed:
                    for table in ('jobs', 'job_attempts', 'journal'):
                        self.admin.execute('ANALYZE agentos.' + table)
                with self.database.read_snapshot(self.scope) as conn:
                    rows = conn.execute(service_jobs.QUEUED_QUERY, args).fetchall()
                    result = conn.execute('EXPLAIN (ANALYZE, FORMAT JSON) ' + service_jobs.QUEUED_QUERY,
                                          args).fetchone()
                nodes = list(plan_nodes(result['QUERY PLAN'][0]['Plan']))
                self.assertEqual(rows, [{'id': f'recovery-{number:06d}'} for number in (1, 2, 3)])
                journal = [node for node in nodes if node.get('Relation Name') == 'journal']
                self.assertEqual(len(journal), 1, journal)
                self.assertNotEqual(journal[0]['Node Type'], 'Seq Scan', journal)
                self.assertEqual(journal[0]['Actual Loops'], 4, journal)

    def test_only_current_errored_land_attempts_with_original_principal_are_reconciled(self):
        self.seed(1, 3, code='worker_outcome_unknown')
        self.seed(4, 4, code='other_error')
        self.seed(5, 5, code='worker_outcome_unknown', status='done')
        self.seed(6, 6, code='worker_outcome_unknown', kind='plan')
        self.seed(7, 7, code='worker_outcome_unknown', principal=self.reader)
        self.seed(8, 8, code='worker_outcome_unknown', project=self.private)
        self.seed(9, 9, code='worker_outcome_unknown')
        with self.admin.transaction():
            self.admin.execute("INSERT INTO agentos.job_attempts(workspace_id,project_id,job_id,attempt,status) "
                "VALUES(%s,%s,'recovery-000009',2,'queued')", (self.scope.workspace, self.project))
            self.admin.execute("UPDATE agentos.jobs SET current_attempt=2 WHERE workspace_id=%s "
                               "AND id='recovery-000009'", (self.scope.workspace,))
        jobs, calls, _ = self.recover_calls()
        self.assertEqual(calls, [mock.call(jobs, f'recovery-{number:06d}', expected_version=number,
                                          automatic=True) for number in (1, 2, 3)])

    def test_a_job_that_cannot_be_settled_does_not_stop_the_jobs_after_it(self):
        from agentos.storage.database import StorageError
        self.seed(1, 3, code='worker_outcome_unknown')
        jobs = SimpleNamespace(graph=self.graph)
        refusal = StorageError('storage.landing_completion_unproven')
        landing_continuation._reported.clear()
        with mock.patch.object(landing_jobs, 'reconcile', side_effect=[refusal, None, None]) as reconcile, \
                self.assertLogs(landing_continuation.LOG, 'WARNING') as logged:
            landing_continuation.recover(jobs)
            reconcile.side_effect = [refusal, None, None]
            landing_continuation.recover(jobs)
        self.assertEqual([call.args[1] for call in reconcile.call_args_list],
                         [f'recovery-{number:06d}' for number in (1, 2, 3)] * 2)
        self.assertEqual(len(logged.records), 1)
        self.assertIn('recovery-000001', logged.output[0])
        self.assertIn('storage.landing_completion_unproven', logged.output[0])

    def test_recovery_preserves_oldest_first_limit(self):
        self.seed(1, 105, code='worker_outcome_unknown')
        self.admin.execute("UPDATE agentos.jobs SET accepted_at='2025-01-01' WHERE workspace_id=%s "
                           "AND id='recovery-000105'", (self.scope.workspace,))
        jobs, calls, _ = self.recover_calls()
        self.assertEqual(calls, [mock.call(jobs, f'recovery-{number:06d}', expected_version=number,
                                          automatic=True) for number in (105, *range(1, 100))])

    def test_version_33_upgrade_reruns_with_existing_index_and_record(self):
        with self.admin.transaction():
            self.admin.execute('DELETE FROM agentos.schema_versions WHERE version=33')
            schema.install(self.admin, runtime_role='aos_runtime')
            schema._upgrade_v33(self.admin)
            self.assertEqual(self.admin.execute('SELECT version,digest FROM agentos.schema_versions '
                                               'ORDER BY version').fetchall(), schema.expected_versions())
            definition = self.admin.execute("SELECT indexdef FROM pg_indexes WHERE schemaname='agentos' "
                                            "AND indexname='attempts_unknown_outcome'").fetchone()[0]
            self.assertIn("status = 'error'", definition)
            self.assertIn("error_code = 'worker_outcome_unknown'", definition)
