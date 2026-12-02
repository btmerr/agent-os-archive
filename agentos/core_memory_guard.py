"""Memory backstop for the core's own Python processes, run by the supervisor.

On 2026-11-14 the Brain (a child of serve, not of the supervisor) grew to
4-5 GB and the kernel OOM killer stopped it four times. Its in-process heap
ceiling did not act in time, and an operator ran a guard from a Mac. This
guard runs on a daemon thread in the core supervisor. It reads only /proc and
the policy file, never the database, so it still works when the database or
the plane loops are stuck.

Every SAMPLE_SECONDS it reads VmRSS for each agentos Python process in the
supervisor's process tree (children and grandchildren) that the supervisor's
user owns. It stops a process whose RSS is above ``storage.heap_exit_mb``
plus MARGIN_MB, so the in-process ceiling acts first. When MemAvailable is
under PRESSURE_FRACTION of MemTotal, it stops the largest process if that
process is above ``storage.heap_exit_mb``. To stop a process, it sends
SIGUSR1 (thread dump) when the process catches it, then SIGTERM, then
SIGKILL after TERM_WAIT_SECONDS. It never signals PostgreSQL or any process
that is not an agentos Python process.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import signal
import threading
import time

EXIT_POLICY_KEY = 'storage.heap_exit_mb'
DEFAULT_EXIT_MB = 3072
MARGIN_MB = 512
SAMPLE_SECONDS = 5.0
PRESSURE_FRACTION = 0.05
DUMP_WAIT_SECONDS = 2.0
TERM_WAIT_SECONDS = 15.0
STOP_INTERVAL_SECONDS = 60.0
MB = 1024 * 1024
#: SigCgt bit for SIGUSR1, which is signal 10 on Linux (the only /proc host).
SIGUSR1_MASK = 1 << (10 - 1)


def exit_mb(state_root) -> int:
    """The policy ceiling in MB; DEFAULT_EXIT_MB when it is 0 or unreadable."""
    try:
        from . import policy
        value = policy.PolicyStore(policy.policy_path(Path(state_root))).get_int(EXIT_POLICY_KEY)
    except Exception:
        return DEFAULT_EXIT_MB
    return value if value > 0 else DEFAULT_EXIT_MB


def record_incident(state_root, *, component, cause, detail='', now=None) -> dict:
    """Use agentos.incidents when present; otherwise append the same spool line."""
    try:
        from . import incidents
    except ImportError:
        incidents = None
    if incidents is not None:
        return incidents.record(state_root, component=component, cause=cause,
                                detail=detail, now=now)
    row = {'at': time.time() if now is None else now, 'component': component, 'cause': cause,
           'detail': str(detail)[:500], 'mission_id': None,
           'fingerprint': hashlib.sha256(f'{component}\0{cause}'.encode()).hexdigest()[:16]}
    try:
        spool = Path(state_root) / 'incidents' / 'spool.jsonl'
        spool.parent.mkdir(parents=True, exist_ok=True)
        with spool.open('a') as handle:
            handle.write(json.dumps(row, sort_keys=True) + '\n')
    except OSError:
        pass
    return row


def status_line(payload):
    print(json.dumps(payload, sort_keys=True), flush=True)


class MemoryGuard:
    def __init__(self, state_root, *, root_pid=None, uid=None, proc_root='/proc',
                 clock=time.monotonic, kill=os.kill, sleep=time.sleep,
                 record=record_incident, emit=status_line, limit_mb=None):
        self.state_root = state_root
        self.root_pid = os.getpid() if root_pid is None else root_pid
        self.uid = os.getuid() if uid is None else uid
        self.proc = Path(proc_root)
        self.clock, self.kill, self.sleep = clock, kill, sleep
        self.record, self.emit = record, emit
        self.limit_mb = limit_mb
        self.last_stop = {}

    def _read(self, *parts):
        try:
            return self.proc.joinpath(*parts).read_bytes()
        except OSError:
            return None

    def _status(self, pid):
        raw = self._read(str(pid), 'status')
        if raw is None:
            return None
        rows = (line.split(':', 1) for line in raw.decode(errors='replace').splitlines())
        return {row[0]: row[1].strip() for row in rows if len(row) == 2}

    def _identity(self, pid):
        """Start time from /proc/<pid>/stat, so a reused pid is never signalled."""
        raw = self._read(str(pid), 'stat')
        fields = raw.decode(errors='replace').rsplit(')', 1)[-1].split() if raw else []
        return fields[19] if len(fields) > 19 else None

    def processes(self):
        """Agentos Python processes below root_pid that this user owns."""
        table = {}
        for entry in self.proc.iterdir() if self.proc.is_dir() else ():
            status = self._status(entry.name) if entry.name.isdigit() else None
            if status is not None:
                table[int(entry.name)] = status
        below, frontier = [], [self.root_pid]
        while frontier:
            parent = frontier.pop()
            kids = [pid for pid, row in table.items() if row.get('PPid') == str(parent)]
            below.extend(kids)
            frontier.extend(kids)
        found = []
        for pid in below:
            row = table[pid]
            argv = [part.decode(errors='replace') for part in
                    (self._read(str(pid), 'cmdline') or b'').split(b'\0') if part]
            uid = (row.get('Uid') or '').split()
            if (not argv or not os.path.basename(argv[0]).startswith('python')
                    or not any('agentos' in part for part in argv)
                    or uid[:1] != [str(self.uid)] or row.get('State', '').startswith('Z')):
                continue
            try:
                rss = int(row.get('VmRSS', '0 kB').split()[0]) * 1024
                caught = int(row.get('SigCgt', '0'), 16)
            except ValueError:
                continue
            found.append({'pid': pid, 'rss': rss, 'command': ' '.join(argv)[:160],
                          'dumps': bool(caught & SIGUSR1_MASK), 'identity': self._identity(pid)})
        return found

    def memory(self):
        info = {}
        for line in (self._read('meminfo') or b'').decode(errors='replace').splitlines():
            key, _, rest = line.partition(':')
            if rest.split():
                info[key] = int(rest.split()[0]) * 1024
        pressure = None
        for line in (self._read('pressure', 'memory') or b'').decode(errors='replace').splitlines():
            if line.startswith('some '):
                pressure = float(dict(p.split('=') for p in line.split()[1:]).get('avg10', 0))
        return {'total': info.get('MemTotal'), 'available': info.get('MemAvailable'),
                'pressure_avg10': pressure}

    def check(self):
        """One sample; returns the stops it made."""
        ceiling = (self.limit_mb or exit_mb(self.state_root)) * MB
        found, memory = self.processes(), self.memory()
        targets = [(row, 'rss_over_limit') for row in found if row['rss'] > ceiling + MARGIN_MB * MB]
        total, available = memory['total'], memory['available']
        if not targets and found and total and available is not None \
                and available < PRESSURE_FRACTION * total:
            largest = max(found, key=lambda row: row['rss'])
            if largest['rss'] > ceiling:
                targets = [(largest, 'memory_pressure')]
        now = self.clock()
        self.last_stop = {key: at for key, at in self.last_stop.items()
                          if now - at < STOP_INTERVAL_SECONDS}
        stops = []
        for row, cause in targets:
            key = (row['pid'], row['identity'])
            if key not in self.last_stop:
                self.last_stop[key] = now
                stops.append(self.stop(row, cause, ceiling, memory))
        return stops

    def _signal(self, row, signum):
        if self._identity(row['pid']) != row['identity']:
            return False
        try:
            self.kill(row['pid'], signum)
        except ProcessLookupError:
            return False
        return True

    def _alive(self, row):
        status = self._status(row['pid'])
        return (status is not None and not status.get('State', '').startswith('Z')
                and self._identity(row['pid']) == row['identity'])

    def stop(self, row, cause, ceiling, memory):
        signals = []
        if row['dumps'] and self._signal(row, signal.SIGUSR1):
            signals.append('SIGUSR1')
            self.sleep(DUMP_WAIT_SECONDS)
        if self._signal(row, signal.SIGTERM):
            signals.append('SIGTERM')
            deadline = self.clock() + TERM_WAIT_SECONDS
            while self._alive(row) and self.clock() < deadline:
                self.sleep(0.5)
            if self._alive(row) and self._signal(row, signal.SIGKILL):
                signals.append('SIGKILL')
        detail = (f"pid={row['pid']} rss_mb={row['rss'] // MB} limit_mb={ceiling // MB}"
                  f" margin_mb={MARGIN_MB} available_mb={(memory['available'] or 0) // MB}"
                  f" pressure_avg10={memory['pressure_avg10']} signals={','.join(signals)}"
                  f" command={row['command']}")
        self.record(self.state_root, component='memory_guard', cause=cause, detail=detail)
        line = {'event': 'supervisor.memory_guard_stop', 'cause': cause, 'pid': row['pid'],
                'rss_mb': row['rss'] // MB, 'limit_mb': ceiling // MB, 'signals': signals,
                'available_mb': (memory['available'] or 0) // MB,
                'pressure_avg10': memory['pressure_avg10'], 'command': row['command']}
        self.emit(line)
        return line

    def run(self, stop, interval=SAMPLE_SECONDS):
        while not stop.wait(interval):
            try:
                self.check()
            except Exception as exc:  # the backstop must outlive one bad sample
                self.emit({'event': 'supervisor.memory_guard_error', 'error': type(exc).__name__})


def start_guard(state_root, stop, *, proc_root='/proc', **options):
    """Start the guard thread where /proc exists (the Linux core); else None."""
    if not Path(proc_root, 'meminfo').is_file():
        return None
    guard = MemoryGuard(state_root, proc_root=proc_root, **options)
    thread = threading.Thread(target=guard.run, args=(stop,), name='memory-guard', daemon=True)
    thread.start()
    return thread
