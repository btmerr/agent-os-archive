"""Bounded readiness checks for the selected operating database."""

import json
import os
from pathlib import Path
import shutil
import threading
import time

from agentos.ids import utc_now
from .database import require_project, StorageError


def state(graph):
    from psycopg.errors import QueryCanceled, LockNotAvailable
    from psycopg_pool import PoolTimeout
    from .schema import expected_versions
    expected = expected_versions()
    try:
        with graph.database.transaction(graph.scope, snapshot=True, pool_timeout=0.05,
                                        statement_timeout_ms=50) as conn:
            require_project(conn, graph.scope, graph.project)
            rows = conn.execute('SELECT version,digest FROM schema_versions ORDER BY version').fetchall()
            actual = [(row['version'], row['digest']) for row in rows]
            return ('ready' if actual == expected else 'incompatible', actual[-1][0] if actual else None, expected[-1][0])
    except (QueryCanceled, LockNotAvailable, PoolTimeout):
        return 'busy', None, expected[-1][0]
    except Exception:
        return 'unavailable', None, expected[-1][0]


def descriptor(service):
    status, actual, expected = state(service.graph)
    return {'backend': 'postgresql', 'path': None, 'canonical': True,
        'exists': status == 'ready' and actual == expected, 'size_bytes': None}


GIB = 1024 ** 3
EVICTION_WARNING_SECONDS = 24 * 3600


DISK_FLOOR_ENV = 'AGENTOS_DISK_FLOOR_BYTES'


def disk_floor_bytes():
    """The one execution floor: the deploy gate already refuses below it.

    ``AGENTOS_DISK_FLOOR_BYTES`` sets a different floor for one host (0
    disables it). Disposable gate shards and proof processes run with 0:
    the Fly gate machine has about 7 GiB free, so the default floor held
    every dispatch there and turned the admission and fast-path lanes
    red on 2026-09-16. An unreadable value keeps the default."""
    from agentos.deploy import DISK_FLOOR_BYTES
    raw = os.environ.get(DISK_FLOOR_ENV)
    if raw is None:
        return DISK_FLOOR_BYTES
    try:
        value = int(raw)
    except ValueError:
        return DISK_FLOOR_BYTES
    return DISK_FLOOR_BYTES if value < 0 else value


def disk_readiness(state_root, *, usage=None, now=None):
    """Free disk against the execution floor plus the repository-index
    cache ceiling and its eviction record. Cheap by construction: one
    statvfs and one small JSON read, never a walk of the cache."""
    from agentos.repository_index import _effective_cache_byte_ceiling
    root = Path(state_root)
    # A state root that does not exist yet (a fresh proof or first start)
    # reports the volume of its nearest existing ancestor.
    probe = root
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    free = int((usage or shutil.disk_usage)(probe).free)
    floor = disk_floor_bytes()
    now = time.time() if now is None else now
    record = {}
    try:
        loaded = json.loads((root / 'repository-index' / 'evictions.json').read_text(encoding='utf-8'))
        record = loaded if isinstance(loaded, dict) else {}
    except (OSError, UnicodeError, json.JSONDecodeError):
        pass
    evictions = {'count': int(record.get('count') or 0), 'bytes': int(record.get('bytes') or 0),
                 'last_at': record.get('last_at')}
    warnings = []
    if free < floor:
        warnings.append(f'free disk {free / GIB:.1f} GiB is below the {floor / GIB:.0f} GiB execution floor')
    last_at = evictions['last_at']
    if evictions['count'] and isinstance(last_at, (int, float)) and now - last_at <= EVICTION_WARNING_SECONDS:
        warnings.append(f"repository index cache evicted {evictions['count']} entries "
                        f"({evictions['bytes'] / GIB:.2f} GiB) within the last 24 hours")
    return {'free_bytes': free, 'floor_bytes': floor, 'below_floor': free < floor,
            'repository_index_cache': {'ceiling_bytes': _effective_cache_byte_ceiling(), 'evictions': evictions},
            'warnings': warnings}


def execution_disk_blocker(state_root, *, usage=None):
    """Admission text that holds new execution below the floor, else None."""
    free = int((usage or shutil.disk_usage)(Path(state_root)).free)
    floor = disk_floor_bytes()
    if free >= floor:
        return None
    return f'queued: disk below floor ({free / GIB:.1f} GiB free < {floor / GIB:.0f} GiB)'


def dispatchability(graph, state_root=None):
    """Separate service activation health from workspace admission readiness.

    With a state root the projection also carries ``disk`` readiness, and a
    state root below the execution floor holds dispatch: admission refuses
    new execution there, so readiness says so with the same reason."""
    from .capacity import occupants
    try:
        with graph.database.transaction(graph.scope, snapshot=True, pool_timeout=0.05,
                                        statement_timeout_ms=50) as conn:
            occupants(conn, graph.scope)
        result = {'missions_dispatchable': True, 'missions_dispatchable_reason': None}
    except StorageError as exc:
        result = {'missions_dispatchable': False, 'missions_dispatchable_reason': str(exc)}
    except Exception:
        result = {'missions_dispatchable': False, 'missions_dispatchable_reason': 'storage.capacity_read_unavailable'}
    if state_root is None:
        return result
    disk = disk_readiness(state_root)
    if disk['below_floor']:
        result = {**result, 'missions_dispatchable': False, 'missions_dispatchable_reason': 'disk.below_floor'}
    return {**result, 'disk': disk}


READINESS_PROBE_MAX_AGE_SECONDS = 30.0


class ReadinessProbe:
    """The durable readiness reads, taken off the request path.

    On the hosted core the graph reads queue behind postgres checkpoints
    and ``journal_heads`` row-lock holds, so ``state`` and
    ``dispatchability`` stalled ``/api/v1/readiness`` for 0.1-1.4 s per
    request in 15-35 s windows about once a minute (29 of 180 probes
    answered 503 on 2026-10-12). A background tick takes them here; the route
    reads the latest snapshot and reports its age. A snapshot older than
    ``max_age`` no longer proves a live service, so the route answers not
    ready instead of serving a stale ``ready``."""

    def __init__(self, graph, state_root, *, max_age=READINESS_PROBE_MAX_AGE_SECONDS,
                 clock=time.monotonic):
        self.graph, self.state_root = graph, state_root
        self.max_age, self.clock = float(max_age), clock
        self._lock = threading.Lock()
        self._snapshot = None

    def refresh(self):
        """Take the slow reads now and publish them; never raises on their behalf."""
        started = self.clock()
        snapshot = {'state': state(self.graph), 'admission': dispatchability(self.graph, self.state_root),
                    'observed_at': utc_now()}
        snapshot['probe_ms'] = round((self.clock() - started) * 1000, 3)
        snapshot['taken_at'] = self.clock()
        with self._lock:
            self._snapshot = snapshot
        return snapshot

    def snapshot(self):
        """The latest published reads, or None before the first refresh."""
        with self._lock:
            return self._snapshot

    def current(self):
        """The latest reads; only the first request before any tick takes them itself."""
        return self.snapshot() or self.refresh()

    def describe(self, snapshot, *, now=None):
        """Age and freshness of one snapshot for the readiness body."""
        now = self.clock() if now is None else now
        age_ms = round(max(0.0, now - snapshot['taken_at']) * 1000, 3)
        fresh = age_ms <= self.max_age * 1000
        return {'source': 'background', 'status': 'fresh' if fresh else 'stale', 'fresh': fresh,
                'observed_at': snapshot['observed_at'], 'age_ms': age_ms,
                'max_age_ms': round(self.max_age * 1000, 3), 'probe_ms': snapshot['probe_ms']}


def readiness_reads(service, probe=None):
    """The readiness route's durable reads: (graph status, actual schema,
    expected schema, admission, freshness). With a probe they come from its
    latest snapshot; without one they run now, on the request."""
    if probe is None:
        return (*state(service.graph), dispatchability(service.graph, service.state_root),
                {'source': 'request', 'status': 'fresh', 'fresh': True, 'age_ms': 0.0})
    snapshot = probe.current()
    return (*snapshot['state'], snapshot['admission'], probe.describe(snapshot))
