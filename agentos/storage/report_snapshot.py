"""Private disposable report inputs from one scoped PostgreSQL snapshot.

SQLite here is an analytical file, never a live backend or a recovery source.
No credential or operational command tables are exported.

Graph nodes and edges are append-only. Each takes its position under the
workspace graph head row lock, so a row committed later always has a higher
position. A report root therefore keeps its last export in a private cache
and copies only the rows appended since then; at an unchanged journal head
position the cached export is reused whole. Every call still runs the full
access checks, and the result holds the same rows a full export would write.
"""

from contextlib import closing, contextmanager
import ctypes
import errno
import fcntl
import hashlib
import heapq
import itertools
import json
import os
from pathlib import Path
import shutil
import sqlite3
import sys
import time
from uuid import uuid4

from agentos.graph import _DDL, SCHEMA_VERSION
from .bookkeeping import require_coverage
from .database import Database, Scope, StorageError, require_project
from .runtime import private_text, read_config, selected_config

CACHE_DIRECTORY = 'report-snapshots'
# When set, this directory holds the report cache and the per-report files
# instead of the state root and TMPDIR. Keeping both on one file system lets
# an unchanged report be a hard link to the cached export rather than a
# copy (ext4 has no copy-on-write); the files must stay on disk, because a
# 1 GB export in memory (/dev/shm) starved the hosted core (2026-10-11).
REPORT_ROOT_ENV = 'AGENTOS_REPORT_ROOT'


def report_temp_root():
    """The directory for disposable report files, or None for the default TMPDIR."""
    value = os.environ.get(REPORT_ROOT_ENV, '').strip()
    return value or None


# A process killed mid-report (restart, heap exit, release) never runs its
# TemporaryDirectory cleanup. On the core twelve 1.2 GB observation snapshots
# accumulated and a release deferred on the disk floor (2026-10-14).
REPORT_DIRECTORY_PREFIXES = ('agentos-observation-', 'aos-scoreboard-', 'agentos-report-')
REPORT_OWNER_FILE = '.owner-pid'
#: No report holds its directory this long; older ones are leftovers even if
#: their recorded process id was reused after a restart.
ORPHANED_REPORT_SECONDS = 6 * 3600


def _owner_alive(directory):
    """True or False for a recorded owner process; None when none is recorded."""
    try:
        os.kill(int((directory / REPORT_OWNER_FILE).read_text().strip()), 0)
    except (OSError, ValueError) as exc:
        return {ProcessLookupError: False, PermissionError: True}.get(type(exc))
    return True


def sweep_orphaned_report_directories(root=None, *, now=None):
    """Remove report directories whose process is gone, or that are older than any report."""
    import tempfile
    base = Path(root) if root else Path(tempfile.gettempdir())
    clock = time.time() if now is None else now
    removed = []
    try:
        entries = list(base.iterdir())
    except OSError:
        return removed
    for entry in entries:
        if not entry.name.startswith(REPORT_DIRECTORY_PREFIXES) or entry.is_symlink() or not entry.is_dir():
            continue
        try:
            age = clock - entry.stat().st_mtime
        except OSError:
            continue
        if _owner_alive(entry) is False or age > ORPHANED_REPORT_SECONDS:
            shutil.rmtree(entry, ignore_errors=True)
            removed.append(entry.name)
    return removed


@contextmanager
def report_directory(prefix, root=None):
    """A disposable report directory that records its owner and sweeps leftovers first."""
    import tempfile
    sweep_orphaned_report_directories(root)
    with tempfile.TemporaryDirectory(prefix=prefix, dir=root) as directory:
        (Path(directory) / REPORT_OWNER_FILE).write_text(str(os.getpid()))
        yield directory
# A cached export is rebuilt in full at least this often.
FULL_EXPORT_SECONDS = 86400
_REPORT_DDL = _DDL + """
    CREATE TABLE missions (mission_id TEXT PRIMARY KEY, state TEXT, run_id TEXT,
        updated_at TEXT, decision_id TEXT, blocked_reason TEXT);
    CREATE TABLE mission_workflow (mission_id TEXT PRIMARY KEY, state TEXT, version INTEGER);
    CREATE TABLE planning_jobs (job_id TEXT PRIMARY KEY, kind TEXT, request_json TEXT,
        result_json TEXT, current_attempt INTEGER);
    CREATE VIEW planning_job_attempts AS
        SELECT job_id, current_attempt AS attempt, 'done' AS status FROM planning_jobs;
"""
_LAYOUT = hashlib.sha256(f'{SCHEMA_VERSION}\0{_REPORT_DDL}'.encode()).hexdigest()
# (table, source, fields, order, append-only position column or None)
_TABLES = (
    ('nodes', 'graph_nodes', 'id,type,schema_version,payload,provenance,digest,chain_hash,envelope_commitment,envelope_chain_hash,created_at', 'source_order', 'source_order'),
    ('edges', 'graph_edges', 'id,src,dst,type,kind,weight,method,created_at,commitment,chain_hash', 'id', 'id'),
    # A Mission's decision_id comes from its first created or baseline journal
    # row, which never changes; a known one is not read again (_DECIDED), and
    # the rest are read in batches beside the copy (_decisions).
    ('missions', "(SELECT m.*, NULL::text AS decision_id FROM missions m) native_missions",
     'id,state,run_id,updated_at,decision_id,blocked_reason', 'id', None),
    ('mission_workflow', 'missions', 'id,state,version', 'id', None),
    # Only settled queued-idea planning, so a report can name the Mission a
    # plan produced (brain_delegation.settled_job_mission_id). Requests and
    # results live in blobs; the other job kinds and states are not exported.
    ('planning_jobs', "(SELECT * FROM job_current WHERE kind='plan_queued_idea' AND status='done') settled",
     'id,kind,request_ref,result_ref,current_attempt', 'id', None),
)


def export_snapshot(root, target, *, graph=None, workspace=False):
    from .write_budget import admit
    if (skipped := admit()) is not None:
        raise StorageError(skipped.split(':', 1)[0])
    config = read_config(selected_config(root)) if graph is None else {'project': graph.project}
    scope = Scope(config['workspace'], config['principal']) if graph is None else graph.scope
    target = Path(target)
    # Never overwrite a caller's existing graph or follow a symlink.
    descriptor = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    os.close(descriptor)
    database = None
    coverage = 'complete_workspace' if graph is None else 'authorized_projects'
    blobs = _blobs(config, graph)
    try:
        database = (Database(private_text(config['dsn_file']).strip(), max_connections=1)
                    if graph is None else graph.database)
        key = [str(scope.workspace), coverage, None if graph is None or workspace else str(graph.project)]
        with _cache(root, key) as cache:
            with database.transaction(scope, snapshot=True) as conn:
                # Access checks take membership locks; this transaction only
                # selects application data, but cannot use SQL READ ONLY.
                require_project(conn, scope, config['project'])
                if graph is None:
                    require_coverage(conn)
                projects = [str(row['id']) for row in conn.execute(
                    'SELECT id FROM projects WHERE workspace_id=%s ORDER BY id', (scope.workspace,))]
                if graph is not None and not workspace:
                    projects = [str(graph.project)]
                for project in projects:
                    require_project(conn, scope, project)
                position = conn.execute('SELECT position FROM journal_heads WHERE workspace_id=%s',
                                        (scope.workspace,)).fetchone()['position']
                stored = _stored(conn, scope, projects, cache)
                unchanged = stored is not None and stored['metadata']['journal_position'] == position
                # A changed export appends its new rows to the cache in place and
                # shares it: byte-copying the whole cached file for every changed
                # export wrote ~105 MB/s on the core (2026-10-26, idea 01M5WZKAT1).
                grown = (_grow_in_place(conn, scope, projects, cache.directory / stored['file'], stored,
                                        position, coverage, blobs) if stored is not None and not unchanged else None)
                if grown is not None:
                    counts, metadata = grown
                    _clone(cache.directory / stored['file'], target, replace=True, share=True)
                else:
                    if stored is not None:
                        _clone(cache.directory / stored['file'], target, replace=True, share=unchanged)
                    counts = _write(conn, scope, projects, target, stored, blobs, unchanged=unchanged)
                    metadata = _metadata(scope, projects, position, counts, coverage)
                # An unchanged report may share the cached file; its stored
                # report_source stays the cached export's own (same rows).
                if not unchanged and grown is None:
                    _record_source(target, metadata, first=stored is None)
                tails = _tails(conn, scope, projects) if cache is not None and not unchanged else None
            # A revoked or incomplete identity cannot publish a new report.
            with database.transaction(scope) as conn:
                require_project(conn, scope, config['project'])
                if graph is None:
                    require_coverage(conn)
                for project in projects:
                    require_project(conn, scope, project)
            if tails is not None:
                cache.publish(target, dict(metadata=metadata, tails=tails, full_at=metadata['observed_at']
                                           if stored is None else stored['full_at']), stored,
                              grown=grown is not None)
        return metadata
    except BaseException:
        target.unlink(missing_ok=True)
        raise
    finally:
        if database is not None and graph is None:
            database.close()


def _blobs(config, graph):
    """The store holding job requests and results; None leaves them out of the export."""
    from .blobs import BlobStore
    try:
        return graph.blobs if graph is not None else BlobStore(Path(config['blobs_dir']))
    except (KeyError, OSError, StorageError):
        return None


def _metadata(scope, projects, position, counts, coverage):
    return {'backend': 'postgresql', 'workspace': str(scope.workspace),
            'projects': projects, 'journal_position': position, 'counts': counts,
            'observed_at': time.time(), 'read_only': True, 'coverage': coverage}


def _record_source(path, metadata, *, first):
    with closing(sqlite3.connect(path)) as output, output:
        if first:
            output.executemany('INSERT INTO meta VALUES (?,?)', [
                ('schema_version', str(SCHEMA_VERSION)), ('report_source', json.dumps(metadata))])
        else:
            output.execute("UPDATE meta SET value=? WHERE key='report_source'", (json.dumps(metadata),))


def _grow_in_place(conn, scope, projects, cached, stored, position, coverage, blobs):
    """Append this snapshot's new rows to the cached file; None when a reader holds it.

    Graph rows are append-only, so the cached prefix stays valid. Until the
    index records the new counts, Cache.load rejects a partly grown file and
    the next export starts over in full.
    """
    try:
        counts = _write(conn, scope, projects, cached, stored, blobs, unchanged=False)
        metadata = _metadata(scope, projects, position, counts, coverage)
        _record_source(cached, metadata, first=False)
    except sqlite3.Error:
        return None
    return counts, metadata


def _write(conn, scope, projects, target, stored, blobs, *, unchanged):
    """Fill ``target``: everything, or only what changed since ``stored``."""
    counts = {}
    with closing(sqlite3.connect(target)) as output, output:
        if stored is None:
            output.executescript(_REPORT_DDL)
        for table, source, fields, order, column in _TABLES:
            reader, decided = blobs, {}
            if stored is not None and (unchanged or column is not None):
                counts[table] = stored['metadata']['counts'][table]
                if unchanged:
                    continue
                after = stored['tails'][table]
            else:
                after = None
                if stored is not None:
                    reader = _known_bodies(output, table, fields, blobs)
                    decided = _decided(output, table)
                    output.execute(f'DELETE FROM {table}')
                counts[table] = 0
            counts[table] += _copy(conn, output, scope, projects, table, source, fields, order, reader,
                                   None if after is None else (column, after), decided=decided)
    return counts


#: Bytes of earlier export bodies held in memory for reuse; the rest are read again.
KNOWN_BODY_BUDGET = 256 * 1024 * 1024


def _known_bodies(output, table, fields, blobs):
    """A blob reader that serves the bodies the earlier export of ``table`` holds.

    Blobs are content addressed, so a body with the same digest is the same
    blob: a settled job's request and result are read from disk once, not
    on every changed export (1145 settled plans on the core, 2026-11-17).
    """
    positions = [index for index, name in enumerate(fields.split(',')) if name.endswith('_ref')]
    if blobs is None or not positions:
        return blobs
    # Bounded: on 2026-11-25 the unbounded map held every planning request and
    # result and took the watchdog past its 3 GB memory limit within a minute
    # of each start. Bodies past the budget are read from the blob store.
    bodies, held = {}, 0
    for row in output.execute(f'SELECT * FROM {table}'):
        for body in (row[index].encode('utf-8') for index in positions if row[index] is not None):
            if held + len(body) > KNOWN_BODY_BUDGET:
                continue
            digest = hashlib.sha256(body).hexdigest()
            if digest not in bodies:
                bodies[digest] = body
                held += len(body)
    return _KnownBlobs(blobs, bodies)


class _KnownBlobs:
    def __init__(self, store, bodies):
        self.store, self.bodies = store, bodies

    def read(self, reference):
        known = self.bodies.get(reference.get('sha256')) if isinstance(reference, dict) else None
        return known if known is not None else self.store.read(reference)


_DECIDED = 'missions'


def _decided(output, table):
    """The decision_id the earlier export of ``table`` holds, by Mission id.

    It is read from the Mission's first created or baseline journal row,
    which is append-only, so a recorded value never changes. Reading it
    again parsed one journal body per Mission on every changed export and
    passed the 5 s statement bound on the core (2,958 Missions, 2026-11-25).
    """
    if table != _DECIDED:
        return {}
    return dict(output.execute('SELECT mission_id,decision_id FROM missions WHERE decision_id IS NOT NULL'))


def _decisions(conn, scope, mission_ids):
    """Each Mission's decision_id from its first created or baseline journal row.

    One statement per batch of at most 500 Missions. A single correlated
    read for every Mission passed the 5 s statement bound on a first full
    export (2,958 Missions, 2026-11-28), so no export ever finished to be
    reused, and the watchdog's graph observation failed for days.
    """
    if not mission_ids:
        return {}
    rows = conn.execute(
        "SELECT DISTINCT ON (j.stream) substr(j.stream, 9) AS id, convert_from(j.body,'UTF8')::jsonb "
        "#>> '{payload,navigation,decision_id}' AS decision_id FROM journal j "
        "WHERE j.workspace_id=%s AND j.stream=ANY(%s) AND j.kind IN ('mission.created','mission.baseline') "
        "ORDER BY j.stream, j.position",
        (scope.workspace, ['mission:' + mission_id for mission_id in mission_ids])).fetchall()
    return {row['id']: row['decision_id'] for row in rows}


def _project_rows(conn, name, query, params):
    """One project's rows in index order, fetched 500 at a time."""
    with conn.cursor(name=name) as cursor:
        cursor.execute(query, params)
        while rows := cursor.fetchmany(500):
            yield from rows


def _copy(conn, output, scope, projects, table, source, fields, order, blobs, after, decided=None):
    """Copy ``table`` in ``order`` across ``projects``, one ordered cursor per project.

    One query over project_id=ANY(...) had to sort every row of every
    project before its first fetch: the watchdog's full export of eleven
    projects ran past the statement timeout (164 s, 2026-11-28), so it never
    built the cache it grows from and its graph observation failed for days.
    Each project's rows come in order from its (workspace, project, order)
    index and are merged, so the output order is unchanged.
    """
    columns = fields.split(',')
    count = 0
    clause, params = (f' AND {after[0]}>%s', (after[1],)) if after else ('', ())
    query = (f'SELECT {fields},{order} AS report_order FROM {source} WHERE workspace_id=%s '
             f'AND project_id=%s{clause} ORDER BY {order}')
    streams = [_project_rows(conn, f'report_{table}_{index}', query, (scope.workspace, project, *params))
               for index, project in enumerate(projects)]
    merged = heapq.merge(*streams, key=lambda row: row['report_order'])
    try:
        while rows := list(itertools.islice(merged, 500)):
            if table == _DECIDED:
                known = decided or {}
                found = _decisions(conn, scope, [row['id'] for row in rows if row['id'] not in known])
                rows = [dict(row, decision_id=known.get(row['id'], found.get(row['id']))) for row in rows]
            output.executemany(f'INSERT INTO {table} VALUES ({",".join("?" for _ in columns)})',
                [tuple(_value(row[key], key, blobs) for key in columns) for row in rows])
            count += len(rows)
    finally:
        for stream in streams:
            stream.close()
    return count


def _value(value, key, blobs):
    if key in ('payload', 'provenance'):
        return bytes(value).decode('utf-8')
    if key.endswith('_ref'):
        try:  # A missing blob leaves the job unresolved, as before it was exported.
            return blobs.read(value).decode('utf-8') if blobs is not None and value is not None else None
        except (OSError, ValueError, StorageError):
            return None
    return value.isoformat() if hasattr(value, 'isoformat') else value


def _tails(conn, scope, projects):
    """The last exported node and edge, read in the export snapshot."""
    row = conn.execute(
        "SELECT (SELECT json_build_array(source_order,id,chain_hash) FROM graph_nodes WHERE workspace_id=%s "
        "AND project_id=ANY(%s::uuid[]) ORDER BY source_order DESC LIMIT 1) AS node,"
        "(SELECT json_build_array(id,src,dst,created_at,commitment) FROM graph_edges WHERE workspace_id=%s "
        "AND project_id=ANY(%s::uuid[]) ORDER BY id DESC LIMIT 1) AS edge",
        (scope.workspace, projects, scope.workspace, projects)).fetchone()
    return {'nodes': row['node'][0] if row['node'] else 0, 'node': row['node'],
            'edges': row['edge'][0] if row['edge'] else 0, 'edge': row['edge']}


def _stored(conn, scope, projects, cache):
    """The cached export when it is still an exact prefix of this snapshot.

    Graph rows are never updated or deleted by the runtime role, so the
    prefix is fixed once the same last node and edge are still present.
    A restored or replaced history fails that check; a daily full export
    bounds any change made outside the runtime role.
    """
    stored = cache.load() if cache is not None else None
    try:
        tails = stored['tails']
        if (stored['layout'] != _LAYOUT or stored['metadata']['projects'] != projects
                or stored['metadata']['workspace'] != str(scope.workspace)
                or not 0 <= time.time() - stored['full_at'] < FULL_EXPORT_SECONDS):
            return None
    except (KeyError, TypeError):
        return None
    row = conn.execute(
        "SELECT (SELECT json_build_array(source_order,id,chain_hash) FROM graph_nodes "
        "WHERE workspace_id=%s AND source_order=%s) AS node,(SELECT json_build_array(id,src,dst,created_at,commitment) "
        "FROM graph_edges WHERE workspace_id=%s AND id=%s) AS edge",
        (scope.workspace, tails['nodes'], scope.workspace, tails['edges'])).fetchone()
    return stored if (row['node'], row['edge']) == (tails['node'], tails['edge']) else None


class _Cache:
    """One report scope's last export, guarded by an exclusive file lock."""

    def __init__(self, directory, key):
        self.directory, self.key = directory, key
        self.index = directory / f'{key}.json'

    def load(self):
        """The recorded export, if its file still holds exactly the recorded rows."""
        try:
            stored = json.loads(private_text(self.index))
            name = stored['file']
            if not isinstance(name, str) or not name.startswith(self.key + '.') or '/' in name:
                return None
            with closing(sqlite3.connect(f'{(self.directory / name).as_uri()}?mode=ro', uri=True)) as base:
                rows = base.execute('SELECT (SELECT max(rowid) FROM nodes),(SELECT max(id) FROM edges)').fetchone()
            recorded = (stored['metadata']['counts']['nodes'], stored['tails']['edges'])
        except (OSError, ValueError, KeyError, TypeError, StorageError, sqlite3.Error):
            return None
        return stored if tuple(value or 0 for value in rows) == recorded else None

    def publish(self, source, state, stored, *, grown=False):
        """Record ``source`` as the next export: already grown in place, extended, or copied whole."""
        name = stored['file'] if stored is not None else f'{self.key}.{uuid4().hex}.sqlite3'
        staged = self.directory / f'{self.key}.json.{uuid4().hex}'
        try:
            if stored is None:
                _clone(source, self.directory / name)
            elif not grown:
                _extend(self.directory / name, source, stored)
            descriptor = os.open(staged, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            with os.fdopen(descriptor, 'w') as stream:
                json.dump(dict(state, file=name, layout=_LAYOUT), stream)
            os.replace(staged, self.index)
        except (OSError, sqlite3.Error):
            # The report is complete; only the next call's shortcut is lost.
            staged.unlink(missing_ok=True)
            self.index.unlink(missing_ok=True)
            return
        for path in self.directory.glob(f'{self.key}.*'):
            if path.name not in (name, self.index.name, f'{self.key}.lock'):
                path.unlink(missing_ok=True)


def _extend(base, source, stored):
    """Bring the cached file up to ``source``, which is that file plus new rows."""
    with closing(sqlite3.connect(base)) as output:
        output.execute('ATTACH DATABASE ? AS report', (str(source),))
        with output:
            output.execute('INSERT INTO nodes SELECT * FROM report.nodes WHERE rowid>? ORDER BY rowid',
                           (stored['metadata']['counts']['nodes'],))
            output.execute('INSERT INTO edges SELECT * FROM report.edges WHERE id>? ORDER BY id',
                           (stored['tails']['edges'],))
            for table in [name for name, *_, column in _TABLES if column is None]:
                output.execute(f'DELETE FROM {table}')
                output.execute(f'INSERT INTO {table} SELECT * FROM report.{table} ORDER BY rowid')
            output.execute("UPDATE meta SET value=(SELECT value FROM report.meta WHERE key='report_source') "
                           "WHERE key='report_source'")


#: An export file no index names is an abandoned scope's once it is this old
#: (2026-10-26: two 1.1 GB exports from 2026-10-13 that no key referenced).
UNREFERENCED_EXPORT_SECONDS = 24 * 3600


def sweep_unreferenced(directory, *, now=None):
    """Remove old export files that no cache index names; returns their names."""
    now = time.time() if now is None else now
    named = set()
    for index in directory.glob('*.json'):
        try:
            named.add(json.loads(index.read_text()).get('file'))
        except (OSError, ValueError, AttributeError):
            continue
    removed = []
    for path in directory.glob('*.sqlite3'):
        try:
            if path.name not in named and now - path.stat().st_mtime > UNREFERENCED_EXPORT_SECONDS:
                path.unlink()
                removed.append(path.name)
        except OSError:
            continue
    return removed


@contextmanager
def _cache(root, key):
    """Hold the report scope's cache, or yield None when it is unavailable.

    A busy cache is never waited on: that call exports in full and leaves
    the cache to its current holder.
    """
    override = report_temp_root()
    directory = None if root is None else Path(override or root) / CACHE_DIRECTORY
    digest = hashlib.sha256(json.dumps(key).encode()).hexdigest()[:32]
    descriptor = held = None
    try:
        if directory is not None:
            directory.mkdir(mode=0o700, exist_ok=True)
            if not directory.is_symlink():
                descriptor = os.open(directory / f'{digest}.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                held = _Cache(directory, digest)
                sweep_unreferenced(directory)
    except OSError:
        held = None
    try:
        yield held
    finally:
        if descriptor is not None:
            os.close(descriptor)


def _clone(source, target, *, replace=False, share=False):
    """Copy-on-write where the file system allows it, else a byte copy (mode 0600).

    ``share``: the caller will only read ``target`` and never change it, so
    a hard link to ``source`` serves where the file systems allow one.
    """
    target = Path(target)
    if replace:
        target.unlink()
    if share:
        try:
            os.link(source, target)
            return
        except OSError:
            pass
    if sys.platform == 'darwin':
        libc = ctypes.CDLL(None, use_errno=True)
        if libc.clonefile(os.fsencode(source), os.fsencode(target), 0) == 0:
            return
        code = ctypes.get_errno()
        if code not in (errno.EXDEV, errno.ENOTSUP, errno.EOPNOTSUPP):
            raise OSError(code, os.strerror(code), str(target))
    descriptor = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with open(source, 'rb') as reader, os.fdopen(descriptor, 'wb') as writer:
        try:
            fcntl.ioctl(writer.fileno(), 0x40049409, reader.fileno())  # Linux FICLONE
        except OSError:
            shutil.copyfileobj(reader, writer, 1 << 20)
