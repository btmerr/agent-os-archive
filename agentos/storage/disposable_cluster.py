"""Private socket-only PostgreSQL clusters for restore drills and local proofs."""

from contextlib import contextmanager
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import tempfile

from .database import StorageError


def command(argv):
    # A fixed C locale for initdb/pg_ctl: on macOS the postmaster aborts with
    # "became multithreaded during startup" when LANG/LC_ALL are unset or
    # inherited, so callers (proofs, unittest shards) need not remember it.
    environment = {**os.environ, 'LC_ALL': 'C', 'LANG': 'C'}
    try:
        result = subprocess.run([str(item) for item in argv], capture_output=True, timeout=45, env=environment)
    except (OSError, subprocess.TimeoutExpired):
        raise StorageError('storage.disposable_cluster_command_unavailable') from None
    if result.returncode:
        raise StorageError('storage.disposable_cluster_command_failed')


#: Names the process that owns a disposable cluster and its data directory.
OWNER = 'aos-owner.json'
#: A cluster younger than this is never reaped: its owner may still be starting.
REAP_AFTER_SECONDS = 600


def _alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def reap_orphans(binaries, *, now=None, parent=Path('/tmp')):
    """Stop and remove disposable clusters whose owning process is gone.

    A test or proof killed before its finally block left its cluster running:
    on 2026-11-26 twelve such clusters had run idle for three to four days on
    the Mac. Only a cluster this module started carries an owner file, so no
    other database is touched. Returns the roots it removed.
    """
    import json
    import time
    now = time.time() if now is None else now
    removed = []
    for root in sorted(Path(parent).glob('aos-pg-*')):
        marker = root / OWNER
        try:
            owner = json.loads(marker.read_text())
            pid, data = int(owner['pid']), Path(owner['data'])
            if _alive(pid) or now - marker.stat().st_mtime < REAP_AFTER_SECONDS:
                continue
        except (OSError, ValueError, KeyError, TypeError):
            continue
        if (data / 'postmaster.pid').exists():
            try:
                command([Path(binaries) / 'pg_ctl', '-D', data, '-m', 'immediate', '-w', '-t', '30', 'stop'])
            except StorageError:
                continue  # still running: leave it for diagnosis
        shutil.rmtree(data, ignore_errors=True)
        shutil.rmtree(root, ignore_errors=True)
        removed.append(root)
    return removed


@contextmanager
def disposable_postgres(binaries, *, username=None, root=None, resume=False):
    """Socket-only cluster; an explicit private root retains durable data.

    Resuming an already running local cluster borrows it without stopping it.
    Callers must verify its data_directory before using it. Default callers
    still get a fresh disposable directory, removed after successful shutdown.
    """
    from psycopg.conninfo import make_conninfo

    binaries = Path(binaries)
    retained = root is not None
    if not retained:
        reap_orphans(binaries)
    root = Path(root) if retained else Path(tempfile.mkdtemp(prefix='aos-pg-', dir='/tmp')).resolve()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    if root.resolve() != root.absolute() or root.stat().st_mode & 0o077:
        raise StorageError('storage.disposable_cluster_root_invalid')
    data = root / 'data' if retained else Path(tempfile.mkdtemp(prefix='aos-pg-data-')).resolve()
    if not retained:
        import json
        (root / OWNER).write_text(json.dumps({'pid': os.getpid(), 'data': str(data)}))
    borrowed = resume and (data / 'postmaster.pid').exists()
    try:
        if not resume:
            command([binaries / 'initdb', '-D', data, '--no-locale', '--encoding=UTF8',
                     '--auth-local=trust', '--auth-host=reject', *(['-U', username] if username else [])])
        elif (data / 'PG_VERSION').read_text().strip() != '18':
            # A fresh initdb from the given PostgreSQL 18 binaries is 18 by
            # construction; only a resumed data directory needs the check.
            raise StorageError('storage.postgres_18_required')
        # Disposable data never needs crash durability. Every proof cluster
        # otherwise fsyncs each commit and checkpoint on the same disk as the
        # live database; a deploy gate's parallel proofs stalled live
        # statements past their 5 s budget (2026-09-14, three timeouts per
        # gate run, including SELECT pg_database_size()).
        options = f"-k {shlex.quote(str(root))} -h '' -p 5432 -c shared_buffers=16MB"
        if not retained:
            options += " -c fsync=off -c synchronous_commit=off -c full_page_writes=off"
        if not borrowed:
            command([binaries / 'pg_ctl', '-D', data, '-l', root / 'postgres.log',
                     '-o', options, '-w', '-t', '30', 'start'])
        yield make_conninfo(host=str(root), dbname='postgres', port=5432,
                            **({'user': username} if username else {}))
    finally:
        if not borrowed and (data / 'postmaster.pid').exists():
            # A failed stop retains its live data directory for diagnosis.
            command([binaries / 'pg_ctl', '-D', data, '-m', 'fast', '-w', '-t', '30', 'stop'])
        if not retained:
            shutil.rmtree(data)
            shutil.rmtree(root)
