"""Disposable cumulative read deadlines, pool waiting, and clean reuse."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentos.storage.database import Database
from agentos.storage.read_budget import read_budget, request_read, in_request, ReadBudgetExceeded, remaining, unavailable
from tools.postgres_rehearsal import native_fixture, scoped_identity, proof_cli


def prove(binaries):
    from psycopg.conninfo import make_conninfo
    with native_fixture(binaries) as (dsn, admin):
        scope, _, _, _ = scoped_identity(admin, 'read deadline')
        database = Database(make_conninfo(dsn, user='aos_runtime'), max_connections=1)
        try:
            from types import SimpleNamespace
            from agentos.storage.http_contexts import _bounded_get
            def dispatch(request, method):
                assert in_request() and remaining() is None
                with database.transaction(scope) as conn:
                    assert conn.execute('SHOW transaction_timeout').fetchone()['transaction_timeout'] == '0'
                return 'dispatched'
            for path in ('/api/agent/v1/missions', '/api/v1/work',
                         '/api/agent/v1/missions?projection=execution',
                         '/api/v1/cockpit/snapshot', '/api/v1/cockpit/changes?wait=20'):
                assert _bounded_get(SimpleNamespace(path=path, command='GET'),
                    SimpleNamespace(dispatch=dispatch)) == 'dispatched'
                assert not in_request() and remaining() is None
            with read_budget(.3), request_read():
                assert remaining() <= .3
            started = time.monotonic()
            try:
                with read_budget(.3):
                    for _ in range(10):
                        with database.transaction(scope) as conn:
                            conn.execute('SELECT pg_sleep(.08)').fetchone()
            except Exception as exc:
                assert unavailable(exc), type(exc)
            else:
                raise AssertionError('short queries reset the total deadline')
            assert time.monotonic() - started < 1.5
            assert remaining() is None
            with database.transaction(scope) as conn:
                assert conn.execute('SHOW transaction_timeout').fetchone()['transaction_timeout'] == '0'
                assert conn.execute('SELECT 1 AS value').fetchone()['value'] == 1

            def wait_for_pool():
                started = time.monotonic()
                try:
                    with read_budget(.15), database.transaction(scope):
                        raise AssertionError('exhausted pool acquired a connection')
                except Exception as exc:
                    assert unavailable(exc), type(exc)
                assert time.monotonic() - started < 1

            with database.transaction(scope), ThreadPoolExecutor(max_workers=1) as executor:
                executor.submit(wait_for_pool).result(2)
            with read_budget(.15):
                with read_budget(10):
                    assert remaining() < .15
            with read_budget(.01):
                time.sleep(.02)
                try:
                    with database.transaction(scope):
                        pass
                except ReadBudgetExceeded:
                    pass
                else:
                    raise AssertionError('expired request performed SQL')
            with database.transaction(scope) as conn:
                assert conn.execute('SELECT 2 AS value').fetchone()['value'] == 2
            return {'http_reads_have_no_automatic_deadline': True,
                    'request_context_restored': True,
                    'cumulative_sql_deadline': True, 'pool_wait_bounded': True,
                    'no_extension_by_nested_budget': True, 'clean_unbudgeted_reuse': True,
                    'production_connected': False}
        finally:
            database.close()


if __name__ == '__main__':
    proof_cli(prove, __doc__)
