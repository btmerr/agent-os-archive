"""One bounded local metrics history; fixed files survive process restarts."""

from contextlib import contextmanager
import fcntl
import json
import math
import os
import stat
import time

SCHEMA = 'agentos.database-performance.v1'
MAX_BYTES = 8 * 1024 * 1024
MAX_SAMPLE_BYTES = 32 * 1024
MAX_SAMPLES = 1440
MAX_PROCESSES = 4
MAX_AGE = 24 * 60 * 60
# Long commit-order holds: one rolling JSON-lines file plus one rotated
# predecessor, so a restart window's lock evidence outlives the log buffer.
LONG_HOLDS_FILENAME = 'long-holds.jsonl'
LONG_HOLDS_MAX_BYTES = 1024 * 1024
LONG_HOLDS_MAX_ROW_BYTES = 8 * 1024
LONG_HOLDS_READ_LIMIT = 200
_LONG_HOLD_NUMBERS = ('held_seconds', 'wait_seconds', 'ended_at')


def _private(fd, *, directory=False):
    value = os.fstat(fd)
    kind = stat.S_ISDIR if directory else stat.S_ISREG
    if not kind(value.st_mode) or value.st_mode & 0o077 or value.st_uid != os.getuid():
        raise OSError('metrics.unsafe_file')


@contextmanager
def _directory(root, *, create=False):
    parent = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        _private(parent, directory=True)
        if create:
            try:
                os.mkdir('database-performance', mode=0o700, dir_fd=parent)
            except FileExistsError:
                pass
        fd = os.open('database-performance', os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
        try:
            _private(fd, directory=True)
            yield fd
        finally:
            os.close(fd)
    finally:
        os.close(parent)


def _read(fd):
    try:
        descriptor = os.open('history.json', os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
    except FileNotFoundError:
        return []
    with os.fdopen(descriptor, 'rb') as stream:
        _private(stream.fileno())
        if os.fstat(stream.fileno()).st_size > MAX_BYTES:
            return []
        raw = stream.read(MAX_BYTES + 1)
    try:
        document = json.loads(raw)
        samples = document['samples']
        if document['schema'] != SCHEMA or not isinstance(samples, list) or len(samples) > MAX_SAMPLES:
            return []
        for sample in samples:
            if (not isinstance(sample, dict) or sample['role'] not in ('serve', 'worker')
                    or type(sample['observed_at']) not in (int, float) or not math.isfinite(sample['observed_at'])
                    or any(not isinstance(sample.get(key, {}), dict) for key in ('queries', 'pool', 'shared'))
                    or any(not isinstance(sample[key], str) or len(sample[key]) > 80
                           for key in ('process', 'database', 'workspace', 'principal'))
                    or len(_encode(sample)) > MAX_SAMPLE_BYTES):
                return []
        return samples
    except (ValueError, TypeError, KeyError, RecursionError):
        return []


def _encode(value):
    return json.dumps(value, separators=(',', ':'), allow_nan=False).encode()


def bounded(samples, now):
    """Prune incompatible old incarnations before applying count and byte caps."""
    samples = sorted((s for s in samples if 0 <= now - s['observed_at'] <= MAX_AGE),
                     key=lambda s: s['observed_at'])
    processes = list(dict.fromkeys(s['process'] for s in reversed(samples)))[:MAX_PROCESSES]
    candidates = [s for s in samples if s['process'] in processes][-MAX_SAMPLES:]
    rows, total = [], 0
    for sample in reversed(candidates):
        raw = _encode(sample)
        if len(raw) > MAX_SAMPLE_BYTES:
            continue
        if total + len(raw) + 1 > MAX_BYTES - 128:
            break
        rows.append(raw)
        total += len(raw) + 1
    return b'{"schema":' + _encode(SCHEMA) + b',"samples":[' + b','.join(reversed(rows)) + b']}'


def publish(root, sample):
    """Nonblocking writer lease, no per-process files or persistent DB writes."""
    if len(_encode(sample)) > MAX_SAMPLE_BYTES:
        raise ValueError('metrics.sample_too_large')
    with _directory(root, create=True) as fd:
        lock = os.open('.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=fd)
        try:
            _private(lock)
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            samples = _read(fd)
            raw = bounded([*samples, sample], time.time())
            # A crashed publisher leaves at most this one scratch file. Refuse
            # symlinks and special files instead of following or replacing them.
            try:
                scratch = os.open('.next', os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
            except FileNotFoundError:
                pass
            else:
                try:
                    _private(scratch)
                finally:
                    os.close(scratch)
                os.unlink('.next', dir_fd=fd)
            out = os.open('.next', os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=fd)
            try:
                with os.fdopen(out, 'wb') as stream:
                    stream.write(raw)
                os.replace('.next', 'history.json', src_dir_fd=fd, dst_dir_fd=fd)
            finally:
                try:
                    os.unlink('.next', dir_fd=fd)
                except FileNotFoundError:
                    pass
        finally:
            os.close(lock)


def read(root):
    try:
        with _directory(root) as fd:
            return _read(fd)
    except OSError:
        return []


def report(root, *, database, workspace, principal, now=None):
    now = time.time() if now is None else now
    samples = [s for s in read(root) if s['database'] == database and s['workspace'] == str(workspace)
               and s['principal'] == str(principal) and 0 <= now - s['observed_at'] <= MAX_AGE]
    latest = {}
    for sample in sorted(samples, key=lambda s: s['observed_at']):
        latest[sample['process']] = sample
    processes = sorted(latest.values(), key=lambda s: s['observed_at'], reverse=True)[:MAX_PROCESSES]
    for sample in processes:
        sample['age_seconds'] = now - sample['observed_at']
        sample['stale'] = sample['age_seconds'] > 150
    shared = next((s for s in processes if s['role'] == 'serve'), None)
    return dict(available=bool(processes), authority='local_operator',
        processes=[{k: v for k, v in s.items() if k not in ('shared',)} for s in processes],
        shared=None if shared is None else dict(process=shared['process'], stale=shared['stale'],
            observed_at=shared['observed_at'], **shared.get('shared', {})),
        history=dict(samples=len(samples), max_samples=MAX_SAMPLES, max_age_seconds=MAX_AGE,
            max_bytes=MAX_BYTES, max_files=3, max_processes=MAX_PROCESSES))


def append_long_hold(root, record):
    """Append one long-hold row; at the byte cap the file rotates to ``.1``."""
    raw = _encode(record)
    if len(raw) > LONG_HOLDS_MAX_ROW_BYTES:
        raise ValueError('metrics.sample_too_large')
    with _directory(root, create=True) as fd:
        lock = os.open('.holds-lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=fd)
        try:
            _private(lock)
            fcntl.flock(lock, fcntl.LOCK_EX)
            flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW
            out = os.open(LONG_HOLDS_FILENAME, flags, 0o600, dir_fd=fd)
            try:
                _private(out)
                if os.fstat(out).st_size + len(raw) + 1 > LONG_HOLDS_MAX_BYTES:
                    os.close(out)
                    out = None
                    os.replace(LONG_HOLDS_FILENAME, LONG_HOLDS_FILENAME + '.1', src_dir_fd=fd, dst_dir_fd=fd)
                    out = os.open(LONG_HOLDS_FILENAME, flags | os.O_EXCL, 0o600, dir_fd=fd)
                os.write(out, raw + b'\n')
            finally:
                if out is not None:
                    os.close(out)
        finally:
            os.close(lock)


def _read_lines(fd, name):
    try:
        descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
    except FileNotFoundError:
        return []
    with os.fdopen(descriptor, 'rb') as stream:
        _private(stream.fileno())
        if os.fstat(stream.fileno()).st_size > LONG_HOLDS_MAX_BYTES + LONG_HOLDS_MAX_ROW_BYTES:
            return []
        return stream.read(LONG_HOLDS_MAX_BYTES + LONG_HOLDS_MAX_ROW_BYTES).splitlines()


def _long_hold_row(line):
    if len(line) > LONG_HOLDS_MAX_ROW_BYTES:
        return None
    try:
        row = json.loads(line)
        if (not isinstance(row, dict)
                or any(type(row[key]) not in (int, float) or not math.isfinite(row[key])
                       for key in _LONG_HOLD_NUMBERS)
                or not isinstance(row.get('thread'), str) or len(row['thread']) > 80
                or not isinstance(row.get('stack'), list) or len(row['stack']) > 12
                or any(not isinstance(frame, str) or len(frame) > 200 for frame in row['stack'])
                or not isinstance(row.get('rolled_back'), bool)):
            return None
    except (ValueError, TypeError, KeyError, RecursionError):
        return None
    return row


def read_long_holds(root, limit=LONG_HOLDS_READ_LIMIT):
    """The newest ``limit`` persisted long holds, oldest first; unreadable rows are skipped."""
    try:
        with _directory(root) as fd:
            lines = _read_lines(fd, LONG_HOLDS_FILENAME + '.1') + _read_lines(fd, LONG_HOLDS_FILENAME)
    except OSError:
        return []
    rows = []
    for line in reversed(lines):
        row = _long_hold_row(line)
        if row is not None:
            rows.append(row)
            if len(rows) >= limit:
                break
    return rows[::-1]


def long_holds_section(root, limit=50):
    """The operator-facing projection of persisted long commit-order holds."""
    from .database import long_hold_persist_seconds

    return dict(available=True, source='database-performance/' + LONG_HOLDS_FILENAME,
                threshold_seconds=long_hold_persist_seconds(), max_rows=limit,
                rows=read_long_holds(root, limit))


STATEMENT_DAYS = 17
STATEMENT_ROWS = 32
STATEMENT_FILE = 'statement-weeks.json'


def statement_history(root, identity, sample):
    """Daily cumulative statement snapshots, scoped and bounded across restarts.

    Keep the first observation each UTC day. Missing days/reset identities
    remain gaps; callers must never substitute zero for a missing baseline.
    All SQL in samples has already been normalized and redacted.
    """
    with _directory(root, create=True) as fd:
        lease = os.open('.statement-lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600, dir_fd=fd)
        try:
            _private(lease)
            fcntl.flock(lease, fcntl.LOCK_EX)
            try:
                source = os.open(STATEMENT_FILE, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
                with os.fdopen(source, 'rb') as stream:
                    _private(stream.fileno())
                    raw = stream.read(MAX_BYTES + 1)
                document = json.loads(raw) if len(raw) <= MAX_BYTES else {}
                rows = document.get('samples', []) if document.get('identity') == identity else []
                if not isinstance(rows, list) or len(rows) > STATEMENT_DAYS:
                    rows = []
            except (FileNotFoundError, ValueError, TypeError, AttributeError):
                rows = []
            day = int(sample['observed_at'] // 86400)
            rows = [row for row in rows if isinstance(row, dict)
                    and type(row.get('observed_at')) in (int, float)
                    and 0 <= day - int(row['observed_at'] // 86400) < STATEMENT_DAYS]
            if not any(int(row['observed_at'] // 86400) == day for row in rows):
                rows.append(sample)
            rows.sort(key=lambda row: row['observed_at'])
            raw = _encode(dict(identity=identity, samples=rows))
            while len(raw) > MAX_BYTES and rows:
                rows.pop(0)
                raw = _encode(dict(identity=identity, samples=rows))
            # The fixed scratch name is protected by the lease; O_NOFOLLOW
            # and O_EXCL refuse unsafe leftovers instead of truncating them.
            try:
                os.unlink('.statement-next', dir_fd=fd)
            except FileNotFoundError:
                pass
            out = os.open('.statement-next', os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                          0o600, dir_fd=fd)
            with os.fdopen(out, 'wb') as stream:
                stream.write(raw)
            os.replace('.statement-next', STATEMENT_FILE, src_dir_fd=fd, dst_dir_fd=fd)
            return rows
        finally:
            os.close(lease)
