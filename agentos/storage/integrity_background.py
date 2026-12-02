"""Pool-owned, coalesced integrity observations for advisory product reads.

Background refreshes extend a retained proof over appended rows between
hourly full scans. Slow attempts delay the next schedule from completion.
"""

from copy import deepcopy
from contextvars import Context
from threading import Lock, Thread
import time

INTERVAL_SECONDS = 60
# Full audits remain hourly; ordinary refreshes only fold new rows or reuse proof.
FULL_WALK_SECONDS = 3600


def background_refresh_enabled():
    """Policy ``storage.integrity_background_refresh``: off runs no background walk."""
    from agentos import policy
    try:
        return policy.get_bool('storage.integrity_background_refresh')
    except Exception:
        return True


def retry_after(duration, interval=INTERVAL_SECONDS):
    """Seconds to wait after an attempt of ``duration`` before the next one."""
    return interval + max(0, duration - interval)


def refresh_action(entry, token, now, *, interval=FULL_WALK_SECONDS):
    """Choose verify, extend, skip, or hold for one background refresh."""
    if entry is None or entry.get("full_at") is None:
        return "verify"
    if now - entry["full_at"] >= interval:
        return "verify"
    if entry.get("token") == token:
        return "skip"
    if entry.get("healthy") and entry.get("state") is not None:
        return "extend"
    return "hold"


def check_held_cursor_read(cursor_held, worker_outcome):
    """Fail if the interactive read lost the observation cursor or worker."""
    if isinstance(worker_outcome, BaseException):
        raise AssertionError("observation worker failed") from worker_outcome
    if worker_outcome is True:
        raise AssertionError("observation worker finished before cursor release")
    if not cursor_held:
        raise AssertionError("interactive read completed after cursor release")


def check_observation_worker(worker_outcome, thread_alive):
    """Fail if the observation worker timed out, raised, or never finished."""
    if thread_alive:
        raise AssertionError("observation worker timed out")
    if isinstance(worker_outcome, BaseException):
        raise AssertionError("observation worker failed") from worker_outcome
    if worker_outcome is not True:
        raise AssertionError("observation worker did not complete")


def close_observation(observer):
    """Cancel the owned query before joining a pool-owned observation thread."""
    with observer.lock:
        observer.closed = True
        thread = observer.thread
        if observer.connection is not None:
            try:
                observer.connection.cancel_safe(timeout=1)
            except Exception:
                pass
    if thread is not None:
        thread.join()


class Observations:
    def __init__(self):
        self.lock = Lock()
        self.reports = {}
        self.next_at = {}
        self._resume = {}
        self.closed = False
        self.thread = None
        self.connection = None
        # Set by report_walks.install: the reports plane walks, this process reads.
        self.source = None

    def publish(self, workspace, report):
        with self.lock:
            if not self.closed:
                if report.get("healthy") is False:
                    self._invalidate_resume(workspace)
                self._publish(workspace, report)

    def observed(self, workspace, token):
        with self.lock:
            cached = self.reports.get(workspace)
            age = None if cached is None else max(0.0, time.monotonic() - cached[0])
        if self.source is not None:
            document, _status = self.source.read('integrity', str(workspace))
            if document is not None:
                published = max(0.0, time.time() - float(document.get('published') or 0))
                if age is None or published < age:
                    report = dict(document['report'])
                    report['verified_token'] = tuple(report.get('verified_token') or ())
                    cached, age = (None, report), published
        if cached is None:
            return dict(healthy=False, available=False, stale=True, scope='workspace',
                        reason='integrity_observation_pending', current_token=token)
        report = cached[1]
        # The reports plane refreshes every interval and takes time to walk.
        limit = INTERVAL_SECONDS if self.source is None else 2 * INTERVAL_SECONDS
        return {**deepcopy(report), 'current_token': token, 'age_seconds': round(age, 3),
                'stale': report['verified_token'] != token or age > limit,
                'observation_only': True}

    def schedule(self, reader):
        if self.source is not None or not background_refresh_enabled():
            return
        workspace = reader.graph.scope.workspace
        with self.lock:
            now = time.monotonic()
            if (self.closed or now < self.next_at.get(workspace, 0)
                    or self.thread is not None and self.thread.is_alive()):
                return
            self.thread = Thread(target=Context().run, args=(self._refresh, reader), name='graph-integrity-observation', daemon=True)
            try:
                self.thread.start()
            except (RuntimeError, OSError):
                self.thread = None

    def _refresh(self, reader):
        started = time.monotonic()
        workspace = reader.graph.scope.workspace
        try:
            reader.observe(self)
        except Exception:
            # An old observation ages stale. An observation never authorizes
            # effects, and driver exceptions cannot enter product responses.
            pass
        finally:
            duration = max(0.0, time.monotonic() - started)
            with self.lock:
                self.connection = None
                if not self.closed:
                    if workspace not in self.next_at and len(self.next_at) >= 32:
                        self.next_at.pop(next(iter(self.next_at)))
                    self.next_at[workspace] = time.monotonic() + retry_after(duration)

    def plan(self, identity, token, now=None):
        with self.lock:
            if self.closed:
                raise RuntimeError('integrity.observation_stopped')
            entry = self._resume.get(identity)
            action = refresh_action(entry, token, time.monotonic() if now is None else now)
            epoch = 0 if entry is None else entry.get("epoch", 0)
            return action, None if action != "extend" else entry["state"], epoch

    def mark_full(self, identity, workspace):
        with self.lock:
            if self.closed:
                return
            self._bind(identity, workspace)["full_at"] = time.monotonic()

    def touch(self, workspace):
        with self.lock:
            cached = self.reports.get(workspace)
            if cached is not None and not self.closed:
                self.reports[workspace] = (time.monotonic(), cached[1])

    def commit(self, identity, workspace, report, state, token, epoch=0):
        with self.lock:
            if self.closed:
                return
            entry = self._bind(identity, workspace)
            if entry.get("epoch", 0) != epoch:
                return
            healthy = bool(report.get("healthy"))
            entry.update(token=token, healthy=healthy, state=state if healthy else None)
            self._publish(workspace, report)

    def acquired(self, conn):
        with self.lock:
            if self.closed:
                raise RuntimeError('integrity.observation_stopped')
            self.connection = conn

    def released(self):
        with self.lock:
            self.connection = None

    def is_closed(self):
        with self.lock:
            return self.closed

    def close(self):
        close_observation(self)
        with self.lock:
            self.reports.clear()
            self.next_at.clear()
            self._resume.clear()

    def _bind(self, identity, workspace):
        entry = self._resume.get(identity)
        if entry is None:
            if len(self._resume) >= 32:
                self._resume.pop(next(iter(self._resume)))
            entry = self._resume[identity] = {"workspace": workspace}
        entry["workspace"] = workspace
        return entry

    def _publish(self, workspace, report):
        if workspace not in self.reports and len(self.reports) >= 32:
            oldest = next(iter(self.reports))
            self.reports.pop(oldest)
            self.next_at.pop(oldest, None)
            self._drop_workspace(oldest)
        self.reports[workspace] = (time.monotonic(), deepcopy(report))

    def _drop_workspace(self, workspace):
        for key in [key for key, entry in self._resume.items() if entry.get("workspace") == workspace]:
            self._resume.pop(key, None)

    def _invalidate_resume(self, workspace):
        for entry in self._resume.values():
            if entry.get("workspace") == workspace:
                entry["healthy"] = False
                entry["state"] = None
                entry["epoch"] = entry.get("epoch", 0) + 1
