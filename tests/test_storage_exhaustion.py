"""A write that runs out of space fails with storage.disk_full and leaves nothing behind.

Hermetic: Database.transaction runs over a fake pool, so no psycopg or
server is needed, and BlobStore failures are injected at os.fdopen/os.fsync.
The exhaustion drill's volume selection and teardown run over fake platform,
which, command-runner and cluster seams. tests.test_storage_exhaustion_native
proves the server-side path and runs the drill end to end.
"""

from contextlib import contextmanager
import errno
import os
from pathlib import Path
import tempfile
from threading import local
from types import SimpleNamespace
import unittest
from unittest import mock
from uuid import uuid4

from agentos.storage.blobs import BlobStore
from agentos.storage.database import Database, Scope, StorageError
from agentos.storage.exhaustion_drill import (
    MIB, BubblewrapTmpfs, DiskImage, ExhaustionDrill, VolumeUnavailable, run_drill, select_volume,
)


class FakeServerError(Exception):
    """Stands in for a psycopg error carrying a SQLSTATE."""

    def __init__(self, sqlstate):
        super().__init__(f'fixture sqlstate {sqlstate}')
        self.sqlstate = sqlstate


class FakeConnection:
    def __init__(self, *, commit_error=None):
        self.statements, self.outcomes, self.depth = [], [], 0
        self.commit_error = commit_error

    def execute(self, query, params=None):
        self.statements.append(query)

    @contextmanager
    def transaction(self):
        self.depth += 1
        self.outcomes.append('begin')
        try:
            yield self
            if self.depth == 1 and self.commit_error is not None:
                raise self.commit_error
        except BaseException:
            self.outcomes.append('rollback')
            raise
        finally:
            self.depth -= 1
        self.outcomes.append('commit')


class FakePool:
    def __init__(self, connection):
        self.conn, self.returned = connection, 0

    @contextmanager
    def connection(self, timeout=None):
        try:
            yield self.conn
        finally:
            self.returned += 1


def fake_database(connection):
    database = Database.__new__(Database)
    database.pool = FakePool(connection)
    database.long_hold_root = None
    database._transactions = local()
    return database


class DiskFullMappingTest(unittest.TestCase):
    def setUp(self):
        self.scope = Scope(uuid4(), uuid4())

    def run_failing(self, error, *, nested=False, commit_error=None):
        conn = FakeConnection(commit_error=commit_error)
        database = fake_database(conn)
        with self.assertRaises(Exception) as raised:
            with database.transaction(self.scope):
                conn.execute('INSERT fixture')
                if nested:
                    with database.transaction(self.scope):
                        raise error
                elif error is not None:
                    raise error
        self.assertFalse(database.transaction_active)
        self.assertEqual(database.pool.returned, 1)
        self.assertNotIn('commit', conn.outcomes)
        self.assertEqual(conn.outcomes[-1], 'rollback')
        return raised.exception

    def assert_disk_full(self, raised, cause):
        self.assertIs(type(raised), StorageError)
        self.assertEqual(str(raised), 'storage.disk_full')
        self.assertIs(raised.__cause__, cause)

    def test_enospc_rolls_back_and_raises_disk_full(self):
        error = OSError(errno.ENOSPC, 'No space left on device')
        self.assert_disk_full(self.run_failing(error), error)

    def test_sqlstate_53100_rolls_back_and_raises_disk_full(self):
        error = FakeServerError('53100')
        self.assert_disk_full(self.run_failing(error), error)

    def test_a_disk_full_commit_raises_disk_full(self):
        error = FakeServerError('53100')
        self.assert_disk_full(self.run_failing(None, commit_error=error), error)

    def test_a_nested_disk_full_is_named_once_by_the_outermost_block(self):
        error = OSError(errno.ENOSPC, 'No space left on device')
        raised = self.run_failing(error, nested=True)
        self.assert_disk_full(raised, error)
        self.assertNotIsInstance(raised.__cause__, StorageError)

    def test_every_other_error_passes_through_unchanged(self):
        for error in (OSError(errno.EIO, 'I/O error'), OSError('no errno'),
                      FakeServerError('53200'), FakeServerError('40001'),
                      ValueError('fixture'), StorageError('storage.workspace_unavailable')):
            with self.subTest(error=repr(error)):
                raised = self.run_failing(error)
                self.assertIs(raised, error)
                self.assertIsNone(raised.__cause__)

    def test_a_clean_transaction_still_commits(self):
        conn = FakeConnection()
        database = fake_database(conn)
        with database.transaction(self.scope) as bound:
            self.assertIs(bound, conn)
        self.assertEqual(conn.outcomes, ['begin', 'commit'])


class FullStream:
    """A binary file whose writes fail as on a full volume."""

    def __init__(self, stream):
        self.stream = stream

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.stream.close()
        return False

    def fileno(self):
        return self.stream.fileno()

    def write(self, body):
        raise OSError(errno.ENOSPC, 'No space left on device')

    def flush(self):
        self.stream.flush()


class BlobExhaustionTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = BlobStore(Path(directory.name) / 'blobs')
        self.body = b'evidence that must be durable'

    def full_writes(self):
        real = os.fdopen

        def fdopen(descriptor, mode='r', *args, **kwargs):
            stream = real(descriptor, mode, *args, **kwargs)
            return FullStream(stream) if 'w' in mode else stream
        return mock.patch.object(os, 'fdopen', side_effect=fdopen)

    def full_syncs(self):
        return mock.patch.object(os, 'fsync', side_effect=OSError(errno.ENOSPC, 'No space left on device'))

    def test_put_failing_to_write_or_sync_leaves_no_file_and_a_retry_succeeds(self):
        for label, injection in (('write', self.full_writes), ('sync', self.full_syncs)):
            with self.subTest(label=label):
                with injection(), self.assertRaises(OSError) as raised:
                    self.store.put(self.body)
                self.assertEqual(raised.exception.errno, errno.ENOSPC)
                self.assertEqual(list(self.store.root.iterdir()), [])
                reference = self.store.put(self.body)
                self.assertEqual(self.store.read(reference), self.body)
                self.assertEqual([path.name for path in self.store.root.iterdir()], [reference['sha256']])
                self.store.path(reference['sha256']).unlink()


def completed(argv, returncode=0, stdout='', stderr=''):
    return SimpleNamespace(args=argv, returncode=returncode, stdout=stdout, stderr=stderr)


class FakeRunner:
    """Records every command; answers bwrap and hdiutil like a capable host."""

    def __init__(self, *, usage='usage: bwrap [OPTIONS...] --size BYTES --tmpfs DEST', failing=()):
        self.calls, self.usage, self.failing = [], usage, set(failing)

    def __call__(self, argv):
        argv = [str(item) for item in argv]
        self.calls.append(argv)
        if argv[0] == 'bwrap':
            return completed(argv, stdout=self.usage if argv[1:] == ['--help'] else '4242\n')
        return completed(argv, returncode=1 if argv[1] in self.failing else 0)


def which_of(*tools):
    return lambda name: name if name in tools else None


def on(host):
    return lambda: host


class FakeCluster:
    """Stands in for disposable_postgres and records each start and stop."""

    def __init__(self, *, fail_start=False, fail_stop=False):
        self.events, self.fail_start, self.fail_stop = [], fail_start, fail_stop

    @contextmanager
    def __call__(self, binaries, *, root, resume=False):
        self.events.append(('start', Path(binaries), resume))
        if self.fail_start:
            raise StorageError('storage.disposable_cluster_command_failed')
        try:
            yield 'fixture-dsn'
        finally:
            self.events.append(('stop', resume))
            if self.fail_stop:
                # A stop that failed leaves the postmaster's pid file behind.
                (root / 'data').mkdir(parents=True)
                (root / 'data' / 'postmaster.pid').write_text(
                    f"4243\n{root / 'data'}\n1700000000\n5432\nrundir\n\n  0  0\nready   \n")
                raise StorageError('storage.disposable_cluster_command_failed')


class FillFails(ExhaustionDrill):
    """A drill whose fill step fails after the volume and cluster are up."""

    def prepare(self, dsn, mount, connections):
        self.released = []
        connections.callback(self.released.append, dsn)
        return SimpleNamespace(mount=mount)

    def fill(self, session):
        raise StorageError('fixture fill failure')


class VolumeSelectionTest(unittest.TestCase):
    def test_linux_with_a_sized_bwrap_gets_a_capped_tmpfs_wrapper(self):
        runner = FakeRunner()
        plan = select_volume(16 * MIB, platform=on('linux'), which=which_of('bwrap', 'nsenter'), runner=runner)
        self.assertIsInstance(plan, BubblewrapTmpfs)
        self.assertEqual(plan.provider, 'bwrap')
        self.assertEqual(runner.calls, [['bwrap', '--help']])
        wrapper = plan.wrapper(Path('volume'), ['pg_ctl', 'start'])
        self.assertEqual(wrapper[0], 'bwrap')
        at = wrapper.index('--size')
        self.assertEqual(wrapper[at:at + 4], ['--size', str(16 * MIB), '--tmpfs', 'volume'])
        self.assertEqual(wrapper[-3:], ['--', 'pg_ctl', 'start'])

    def test_macos_gets_an_hdiutil_create_attach_and_detach_plan(self):
        runner = FakeRunner()
        plan = select_volume(64 * MIB, platform=on('darwin'), which=which_of('hdiutil'), runner=runner)
        self.assertIsInstance(plan, DiskImage)
        self.assertEqual(plan.provider, 'hdiutil')
        self.assertEqual(runner.calls, [])
        create = plan.create(Path('volume.dmg'))
        self.assertEqual(create[:4], ['hdiutil', 'create', '-size', '64m'])
        self.assertIn('HFS+', create)
        self.assertEqual(create[-1], 'volume.dmg')
        attach = plan.attach_argv(Path('volume.dmg'), Path('volume'))
        self.assertEqual(attach[:2], ['hdiutil', 'attach'])
        self.assertEqual(attach[attach.index('-mountpoint') + 1:], ['volume', 'volume.dmg'])
        self.assertEqual(plan.detach_argv(Path('volume')), ['hdiutil', 'detach', 'volume', '-force'])

    def test_missing_capabilities_get_named_skip_reasons(self):
        cases = (
            ('linux', which_of('nsenter'), FakeRunner(), 'storage.exhaustion_volume_bwrap_missing'),
            ('linux', which_of('bwrap', 'nsenter'), FakeRunner(usage='usage: bwrap [OPTIONS...] --tmpfs DEST'),
             'storage.exhaustion_volume_bwrap_size_unsupported'),
            ('linux', which_of('bwrap'), FakeRunner(), 'storage.exhaustion_volume_nsenter_missing'),
            ('darwin', which_of('bwrap', 'nsenter'), FakeRunner(), 'storage.exhaustion_volume_hdiutil_missing'),
            ('win32', which_of('bwrap', 'nsenter', 'hdiutil'), FakeRunner(),
             'storage.exhaustion_volume_platform_unsupported'),
            ('freebsd14', which_of('bwrap', 'nsenter', 'hdiutil'), FakeRunner(),
             'storage.exhaustion_volume_platform_unsupported'),
        )
        for host, which, runner, reason in cases:
            with self.subTest(host=host, reason=reason):
                with self.assertRaises(VolumeUnavailable) as raised:
                    select_volume(platform=on(host), which=which, runner=runner)
                self.assertEqual(str(raised.exception), reason)
                with tempfile.TemporaryDirectory() as parent:
                    cluster = FakeCluster()
                    report = run_drill('pg', platform=on(host), which=which, runner=runner,
                                       cluster=cluster, parent=parent)
                    self.assertEqual(report, {'skipped': reason})
                    self.assertEqual(cluster.events, [])
                    self.assertEqual(list(Path(parent).iterdir()), [])

    def test_a_bwrap_whose_help_fails_has_no_usable_size(self):
        with self.assertRaises(VolumeUnavailable) as raised:
            select_volume(platform=on('linux'), which=which_of('bwrap', 'nsenter'),
                          runner=lambda argv: completed(argv, returncode=1, stderr='--size'))
        self.assertEqual(str(raised.exception), 'storage.exhaustion_volume_bwrap_size_unsupported')

    def test_volumes_above_64_mib_or_not_whole_mebibytes_are_refused(self):
        for size in (0, 64 * MIB + MIB, 3 * MIB + 1):
            with self.subTest(size=size), self.assertRaises(ValueError):
                select_volume(size, platform=on('linux'), which=which_of('bwrap', 'nsenter'), runner=FakeRunner())


class DrillTeardownTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.parent = Path(directory.name)
        self.binaries = self.parent / 'pg'

    def drill(self, host, runner, cluster, kind=FillFails):
        tools = {'linux': ('bwrap', 'nsenter'), 'darwin': ('hdiutil',)}[host]
        return kind(self.binaries, platform=on(host), which=which_of(*tools), runner=runner,
                    cluster=cluster, parent=str(self.parent))

    def leftovers(self):
        return sorted(path.name for path in self.parent.iterdir() if path != self.binaries)

    def test_linux_holder_namespace_is_entered_only_through_the_pg_ctl_shim(self):
        runner = FakeRunner()
        plan = select_volume(platform=on('linux'), which=which_of('bwrap', 'nsenter'), runner=runner)
        attached = plan.attach(runner, self.parent, self.binaries)
        holder = runner.calls[-1]
        self.assertEqual(holder[:2], ['bwrap', '--dev-bind'])
        self.assertEqual(holder[holder.index('--size'):holder.index('--')],
                         ['--size', str(32 * MIB), '--tmpfs', str(self.parent / 'volume')])
        self.assertEqual(attached.mount, self.parent / 'volume')
        self.assertEqual(attached.binaries, self.parent / 'bin')
        self.assertEqual(os.readlink(attached.binaries / 'initdb'), str(self.binaries / 'initdb'))
        shim = (attached.binaries / 'pg_ctl').read_text()
        self.assertIn(f"exec nsenter -t 4242 -U -m --preserve-credentials {self.binaries / 'pg_ctl'} \"$@\"", shim)
        attached.detach()
        self.assertEqual(runner.calls[-1], ['sh', '-c', 'kill "$1"', 'sh', '4242'])

    def test_a_failed_fill_on_linux_stops_the_cluster_and_releases_the_tmpfs(self):
        runner, cluster = FakeRunner(), FakeCluster()
        drill = self.drill('linux', runner, cluster)
        with self.assertRaises(StorageError) as raised:
            drill.run()
        self.assertEqual(str(raised.exception), 'fixture fill failure')
        self.assertEqual(drill.released, ['fixture-dsn'])
        holder = runner.calls[1]
        workdir = Path(holder[holder.index('--tmpfs') + 1]).parent
        self.assertEqual(cluster.events, [('start', workdir / 'bin', False), ('stop', False)])
        self.assertEqual(runner.calls[-1], ['sh', '-c', 'kill "$1"', 'sh', '4242'])
        self.assertEqual(len(runner.calls), 3)
        self.assertEqual(self.leftovers(), [])

    def test_a_failed_fill_on_macos_stops_the_cluster_and_detaches_the_image(self):
        runner, cluster = FakeRunner(), FakeCluster()
        drill = self.drill('darwin', runner, cluster)
        with self.assertRaises(StorageError):
            drill.run()
        self.assertEqual(drill.released, ['fixture-dsn'])
        self.assertEqual(cluster.events, [('start', self.binaries, False), ('stop', False)])
        self.assertEqual([call[:2] for call in runner.calls],
                         [['hdiutil', 'create'], ['hdiutil', 'attach'], ['hdiutil', 'detach']])
        mount = runner.calls[1][runner.calls[1].index('-mountpoint') + 1]
        self.assertEqual(runner.calls[2], ['hdiutil', 'detach', mount, '-force'])
        self.assertEqual(self.leftovers(), [])

    def test_a_cluster_that_never_starts_still_releases_the_volume(self):
        for host, detach in (('linux', ['sh', '-c', 'kill "$1"', 'sh', '4242']), ('darwin', ['hdiutil', 'detach'])):
            with self.subTest(host=host):
                runner, cluster = FakeRunner(), FakeCluster(fail_start=True)
                with self.assertRaises(StorageError):
                    self.drill(host, runner, cluster).run()
                self.assertEqual(len(cluster.events), 1)
                self.assertEqual(runner.calls[-1][:len(detach)], detach)
                self.assertEqual(self.leftovers(), [])

    def test_a_failed_attach_detaches_nothing_and_removes_its_workdir(self):
        runner, cluster = FakeRunner(failing={'attach'}), FakeCluster()
        with self.assertRaises(StorageError) as raised:
            self.drill('darwin', runner, cluster).run()
        self.assertEqual(str(raised.exception), 'storage.exhaustion_volume_attach_failed')
        self.assertEqual([call[1] for call in runner.calls], ['create', 'attach'])
        self.assertEqual(cluster.events, [])
        self.assertEqual(self.leftovers(), [])

    def test_a_cluster_that_fails_to_stop_keeps_its_data_but_still_releases_the_volume(self):
        runner, cluster = FakeRunner(), FakeCluster(fail_stop=True)
        with self.assertRaises(StorageError) as raised:
            self.drill('darwin', runner, cluster).run()
        self.assertEqual(str(raised.exception), 'storage.disposable_cluster_command_failed')
        self.assertEqual(runner.calls[-1][:2], ['hdiutil', 'detach'])
        (workdir,) = self.leftovers()
        self.assertTrue((self.parent / workdir / 'cluster' / 'data' / 'postmaster.pid').exists())


if __name__ == '__main__':
    unittest.main()
