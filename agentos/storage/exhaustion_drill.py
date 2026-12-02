"""Storage-exhaustion drill on a small disposable volume.

A disposable PostgreSQL cluster keeps agentos.graph_nodes and agentos.journal
on a tablespace whose volume holds at most 64 MiB. The drill preallocates a
ballast table there, writes graph nodes until one fails with
storage.disk_full, and proves the journal and graph verify healthy at the
same head and node count as before that write. It then drops the ballast,
finishes the failed write through the existing graph and writes once more
through a fresh Database, stops and starts the cluster, and verifies again.

Linux volumes are a size-capped bubblewrap tmpfs. Its mount namespace is
held by a small bwrap-wrapped holder, so the tmpfs survives a postmaster
restart, and only pg_ctl (and so the postmaster it starts) enters it through
nsenter. macOS volumes are an hdiutil image, attached and later detached.
Neither needs root. Other platforms, or a host without the tools, get a named
skip reason. Process launching, platform detection and executable lookup go
through the runner, platform and which seams.
"""

from contextlib import ExitStack
from dataclasses import dataclass
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
from typing import Callable

from .database import Database, Scope, StorageError
from .disposable_cluster import disposable_postgres

MIB = 1024 * 1024
MAX_VOLUME_BYTES = 64 * MIB
VOLUME_BYTES = 32 * MIB
BALLAST_BYTES = 4 * MIB
FILL_PAYLOAD_BYTES = 16 * 1024
TABLESPACE = 'exhaustion_volume'
RUNTIME_ROLE = 'aos_runtime'
MOVED_TABLES = ('graph_nodes', 'journal')

# The holder keeps the bwrap mount namespace, and so its tmpfs, alive across
# postmaster restarts. It exits on its own when the drill process is gone.
_HOLDER = 'while kill -0 "$1" 2>/dev/null; do sleep 1; done </dev/null >/dev/null 2>&1 & echo $!'


class VolumeUnavailable(StorageError):
    """This host cannot create a disposable volume; str() names what is missing."""


def run_command(argv):
    """Default runner: a bounded child process with captured text output."""
    return subprocess.run([str(item) for item in argv], capture_output=True, text=True, timeout=60,
                          env={**os.environ, 'LC_ALL': 'C', 'LANG': 'C'})


def current_platform():
    return sys.platform


def _checked(result, step):
    if result.returncode:
        raise StorageError(f'storage.exhaustion_volume_{step}_failed')
    return result


@dataclass(frozen=True)
class Attached:
    mount: Path
    binaries: Path
    detach: Callable[[], object]


@dataclass(frozen=True)
class BubblewrapTmpfs:
    """A tmpfs of `size` bytes in a bwrap mount namespace, entered by pg_ctl only."""

    bwrap: str
    nsenter: str
    size: int
    provider = 'bwrap'

    def wrapper(self, mount, argv):
        return [self.bwrap, '--dev-bind', '/', '/', '--size', str(self.size), '--tmpfs', str(mount), '--', *argv]

    def attach(self, runner, workdir, binaries):
        mount, shim = Path(workdir) / 'volume', Path(workdir) / 'bin'
        mount.mkdir()
        held = _checked(runner(self.wrapper(mount, ['sh', '-c', _HOLDER, 'sh', str(os.getpid())])), 'attach')
        holder = (held.stdout or '').strip()
        if not holder.isdigit():
            raise StorageError('storage.exhaustion_volume_attach_failed')

        def detach():
            return _checked(runner(['sh', '-c', 'kill "$1"', 'sh', holder]), 'detach')
        try:
            shim.mkdir()
            (shim / 'initdb').symlink_to(Path(binaries) / 'initdb')
            entry = shim / 'pg_ctl'
            entry.write_text('#!/bin/sh\nexec ' + shlex.join(
                [self.nsenter, '-t', holder, '-U', '-m', '--preserve-credentials', str(Path(binaries) / 'pg_ctl')])
                + ' "$@"\n')
            entry.chmod(0o700)
        except BaseException:
            detach()
            raise
        return Attached(mount, shim, detach)


@dataclass(frozen=True)
class DiskImage:
    """An HFS+ image of `size` bytes, created, attached and later detached by hdiutil."""

    hdiutil: str
    size: int
    provider = 'hdiutil'

    def create(self, image):
        return [self.hdiutil, 'create', '-size', f'{self.size // MIB}m', '-fs', 'HFS+',
                '-volname', 'aos-exhaustion', '-layout', 'NONE', str(image)]

    def attach_argv(self, image, mount):
        return [self.hdiutil, 'attach', '-nobrowse', '-noautoopen', '-noverify', '-mountpoint', str(mount), str(image)]

    def detach_argv(self, mount):
        return [self.hdiutil, 'detach', str(mount), '-force']

    def attach(self, runner, workdir, binaries):
        image, mount = Path(workdir) / 'volume.dmg', Path(workdir) / 'volume'
        mount.mkdir()
        _checked(runner(self.create(image)), 'create')
        _checked(runner(self.attach_argv(image, mount)), 'attach')
        return Attached(mount, Path(binaries), lambda: _checked(runner(self.detach_argv(mount)), 'detach'))


def select_volume(size=VOLUME_BYTES, *, platform=current_platform, which=shutil.which, runner=run_command):
    """The volume provider for this host, or VolumeUnavailable naming what is missing."""
    if not (0 < size <= MAX_VOLUME_BYTES and size % MIB == 0):
        raise ValueError('storage.exhaustion_volume_size_invalid')
    host = platform()
    if host.startswith('linux'):
        bwrap = which('bwrap')
        if not bwrap:
            raise VolumeUnavailable('storage.exhaustion_volume_bwrap_missing')
        usage = runner([bwrap, '--help'])
        if usage.returncode or '--size' not in f'{usage.stdout or ""}{usage.stderr or ""}':
            raise VolumeUnavailable('storage.exhaustion_volume_bwrap_size_unsupported')
        nsenter = which('nsenter')
        if not nsenter:
            raise VolumeUnavailable('storage.exhaustion_volume_nsenter_missing')
        return BubblewrapTmpfs(bwrap, nsenter, size)
    if host == 'darwin':
        hdiutil = which('hdiutil')
        if not hdiutil:
            raise VolumeUnavailable('storage.exhaustion_volume_hdiutil_missing')
        return DiskImage(hdiutil, size)
    raise VolumeUnavailable('storage.exhaustion_volume_platform_unsupported')


def _require(condition, failure):
    if not condition:
        raise StorageError(f'storage.exhaustion_drill_{failure}')


def _state(admin, workspace):
    """(entries, head hash, nodes) in one snapshot, both chains verified healthy."""
    from . import graph, journal

    with admin.transaction():
        admin.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
        chain = journal.verify(admin, workspace)
        nodes = graph.verify(admin, workspace)
        (count,) = admin.execute('SELECT count(*) FROM agentos.graph_nodes WHERE workspace_id=%s',
                                 (workspace,)).fetchone()
    _require(chain['healthy'] and nodes['healthy'], 'unhealthy')
    return {'entries': chain['entries'], 'head': chain['hash'], 'nodes': count}


def _fill_payload(sequence):
    # Random hex barely compresses, so each write really consumes volume space.
    return {'kind': 'drill.fill', 'sequence': sequence, 'filler': os.urandom(FILL_PAYLOAD_BYTES // 2).hex()}


@dataclass
class Session:
    admin: object
    runtime_dsn: str
    scope: Scope
    project: object
    graph: object


class ExhaustionDrill:
    """One drill run: volume, cluster, fill, verify, free, resume, restart, verify."""

    def __init__(self, binaries, *, size=VOLUME_BYTES, ballast=BALLAST_BYTES, runner=run_command,
                 platform=current_platform, which=shutil.which, cluster=disposable_postgres, parent='/tmp'):
        self.binaries, self.size, self.ballast = Path(binaries), size, ballast
        self.runner, self.platform, self.which = runner, platform, which
        self.cluster, self.parent = cluster, parent

    def run(self):
        """The drill report, or {'skipped': reason} when no volume can be made here."""
        try:
            plan = select_volume(self.size, platform=self.platform, which=self.which, runner=self.runner)
        except VolumeUnavailable as unavailable:
            return {'skipped': str(unavailable)}
        # A short private root keeps the cluster's local connection path short.
        workdir = Path(tempfile.mkdtemp(prefix='aos-exhaustion-', dir=self.parent)).resolve()
        attached = None
        try:
            attached = plan.attach(self.runner, workdir, self.binaries)
            report = self.exercise(attached, workdir / 'cluster')
        finally:
            if attached is not None:
                attached.detach()
            # Like disposable_postgres, a cluster that failed to stop keeps its data.
            if not (workdir / 'cluster' / 'data' / 'postmaster.pid').exists():
                shutil.rmtree(workdir)
        return {'volume': plan.provider, 'volume_bytes': self.size, **report}

    def exercise(self, attached, root):
        with self.cluster(attached.binaries, root=root) as dsn, ExitStack() as connections:
            session = self.prepare(dsn, attached.mount, connections)
            filled = self.fill(session)
            resumed = self.resume(session, filled)
        # Leaving and resuming the retained cluster is a real stop and start.
        with self.cluster(attached.binaries, root=root, resume=True) as dsn, ExitStack() as connections:
            restarted = self.reverify(dsn, session, resumed, connections)
        failed = filled['failed_write']['node_id']
        return {**{key: value for key, value in filled.items() if key != 'failed_write'},
                'failed_node': failed, **resumed, 'after_restart': restarted}

    def prepare(self, dsn, mount, connections):
        """Schema, identity and tablespace; graph and journal moved onto the volume."""
        import psycopg
        from psycopg import sql
        from psycopg.conninfo import make_conninfo
        from .identity import IdentityAdmin
        from .project_graph import ProjectGraph
        from .schema import install

        admin = connections.enter_context(psycopg.connect(dsn, autocommit=True))
        admin.execute(sql.SQL('CREATE ROLE {} LOGIN NOSUPERUSER NOBYPASSRLS').format(sql.Identifier(RUNTIME_ROLE)))
        install(admin, runtime_role=RUNTIME_ROLE)
        identity = IdentityAdmin(admin)
        workspace = identity.workspace('exhaustion-drill')
        principal = identity.principal(workspace, identity.person(workspace, 'drill'), provider='drill', subject='owner')
        project = identity.project(workspace, 'exhaustion')
        identity.membership(workspace, project, principal, 'owner')
        admin.execute(sql.SQL('CREATE TABLESPACE {} LOCATION {}').format(
            sql.Identifier(TABLESPACE), sql.Literal(str(mount))))
        for table in MOVED_TABLES:
            admin.execute(sql.SQL('ALTER TABLE {} SET TABLESPACE {}').format(
                sql.Identifier('agentos', table), sql.Identifier(TABLESPACE)))
        # Plain storage keeps the ballast uncompressed, so dropping it frees its full size.
        admin.execute(sql.SQL('CREATE TABLE public.exhaustion_ballast (filler text STORAGE PLAIN) TABLESPACE {}')
                      .format(sql.Identifier(TABLESPACE)))
        admin.execute("INSERT INTO public.exhaustion_ballast SELECT repeat('b', 2000) FROM generate_series(1, %s)",
                      (self.ballast // 2048,))
        runtime_dsn = make_conninfo(dsn, user=RUNTIME_ROLE)
        database = Database(runtime_dsn)
        connections.callback(database.close)
        session = Session(admin, runtime_dsn, Scope(workspace, principal), project,
                          ProjectGraph(database, Scope(workspace, principal), project))
        # History before the fill, so an unchanged head is a real claim.
        session.graph.put_node('Event', {'kind': 'drill.before_exhaustion'}, {'creator': 'drill'})
        return session

    def fill(self, session):
        """Write until storage.disk_full; the failed write leaves verified history unchanged."""
        from agentos.ids import ulid

        workspace = session.scope.workspace
        start = _state(session.admin, workspace)
        _require(self.located_on_volume(session.admin), 'tables_not_on_volume')
        ballast = session.admin.execute("SELECT pg_relation_size('public.exhaustion_ballast')").fetchone()[0]
        nodes, writes = start['nodes'], 0
        while True:
            _require(writes * FILL_PAYLOAD_BYTES <= 4 * self.size, 'volume_never_filled')
            entries, head = session.admin.execute(
                'SELECT position,hash FROM agentos.journal_heads WHERE workspace_id=%s', (workspace,)).fetchone()
            before = {'entries': entries, 'head': head, 'nodes': nodes}
            node_id, payload = ulid(), _fill_payload(writes)
            try:
                session.graph.put_node('Event', payload, {'creator': 'drill'}, node_id=node_id)
            except StorageError as error:
                if str(error) != 'storage.disk_full':
                    raise
                break
            nodes, writes = nodes + 1, writes + 1
        after = _state(session.admin, workspace)
        _require(after == before, 'history_changed_by_failed_write')
        _require(session.graph.get(node_id) is None, 'failed_write_visible')
        return {'ballast_bytes': ballast, 'writes_before_full': writes, 'before_failure': before,
                'after_failure': after, 'failed_write': {'node_id': node_id, 'payload': payload}}

    def resume(self, session, filled):
        """Free the ballast; the failed write and one more through a fresh Database complete."""
        from agentos.ids import ulid
        from .project_graph import ProjectGraph

        session.admin.execute('DROP TABLE public.exhaustion_ballast')
        failed = filled['failed_write']
        retried = session.graph.put_node('Event', failed['payload'], {'creator': 'drill'}, node_id=failed['node_id'])
        fresh_database = Database(session.runtime_dsn)
        try:
            fresh = ProjectGraph(fresh_database, session.scope, session.project)
            extra_id = ulid()
            extra = fresh.put_node('Event', _fill_payload(-1), {'creator': 'drill'}, node_id=extra_id)
            seen = fresh.get(failed['node_id'])
            _require(seen is not None and seen.digest == retried.digest, 'retried_write_unreadable')
        finally:
            fresh_database.close()
        resumed = _state(session.admin, session.scope.workspace)
        before = filled['before_failure']
        _require(resumed['nodes'] == before['nodes'] + 2 and resumed['entries'] > before['entries'], 'resume_incomplete')
        return {'after_resume': resumed, 'resumed_nodes': {failed['node_id']: retried.digest, extra_id: extra.digest}}

    def reverify(self, dsn, session, resumed, connections):
        """After the restart both chains verify and the resumed nodes read back intact."""
        import psycopg
        from .project_graph import ProjectGraph

        admin = connections.enter_context(psycopg.connect(dsn, autocommit=True))
        restarted = _state(admin, session.scope.workspace)
        _require(restarted == resumed['after_resume'], 'restart_changed_history')
        _require(self.located_on_volume(admin), 'tables_left_volume')
        database = Database(session.runtime_dsn)
        connections.callback(database.close)
        graph = ProjectGraph(database, session.scope, session.project)
        for node_id, digest in resumed['resumed_nodes'].items():
            node = graph.get(node_id)
            _require(node is not None and node.digest == digest and graph.verify(node_id), 'resumed_node_lost')
        return restarted

    @staticmethod
    def located_on_volume(admin):
        (moved,) = admin.execute(
            "SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace "
            "JOIN pg_tablespace t ON t.oid=c.reltablespace "
            "WHERE n.nspname='agentos' AND c.relname = ANY(%s) AND t.spcname=%s",
            (list(MOVED_TABLES), TABLESPACE)).fetchone()
        return moved == len(MOVED_TABLES)


def run_drill(binaries, **options):
    """Run the drill once; see ExhaustionDrill for the seams."""
    return ExhaustionDrill(binaries, **options).run()
