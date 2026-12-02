"""History walks run in one supervised child process, never in serve (#1241).

The scoreboard and the workspace integrity walk read every retained row. On
threads inside serve, the worker or the Brain driver they shared that
process's heap and interpreter, so history growth became an outage there.
Here the reports plane runs them one at a time and publishes each finished
report to a file under ``<state root>/reports``. Every other process reads
the last good report with its age and never walks. The serve supervisor
stops the plane when a walk passes its memory cap or time limit; the last
good report stays, and the walk's status file records the failure.

The factory walk refreshes the graph mart and the seven-day factory report
(``tools/graphmart.py refresh``) once a day, for ``/pulse``. It ran from a
macOS LaunchAgent until the core moved to Fly on 2026-10-09, and no report
was written after that; on the core it runs here, under the same limits.
Its refresh runs in a short-lived child of the plane: the export's heap, about
2.6 GB on the core, leaves with that child instead of staying in the plane.
"""

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import importlib.util
import multiprocessing
import signal
import subprocess
import sys
from threading import Event, Lock, Thread
import time

DIRECTORY = "reports"
KINDS = ("integrity", "scoreboard", "factory")
#: Seconds from one finished walk to the next.
CADENCE_SECONDS = {"integrity": 60, "scoreboard": 300, "factory": 24 * 3600}
#: Seconds from a failed walk to its next attempt.
FAILURE_SECONDS = 300
#: A failed factory refresh is a full export; retry it hourly, not every 5 min.
RETRY_SECONDS = {"factory": 3600}
#: Seconds one walk may run before the supervisor stops the plane.
TIME_LIMIT_SECONDS = {"integrity": 900, "scoreboard": 1800, "factory": 3600}
#: Resident memory the plane may use; AGENTOS_REPORT_WALK_MEMORY_MB overrides.
MEMORY_CAP_MB = 4096
POLL_SECONDS = 5
MODULE = "agentos.storage.report_walks"


def memory_cap_bytes():
    try:
        value = int(os.environ.get("AGENTOS_REPORT_WALK_MEMORY_MB") or MEMORY_CAP_MB)
    except ValueError:
        value = MEMORY_CAP_MB
    return max(256, value) * 1024 * 1024


def retry_seconds(kind):
    return RETRY_SECONDS.get(kind, FAILURE_SECONDS)


def walk_key(kind, graph):
    """Integrity and the factory report cover a workspace; the scoreboard one project."""
    if kind in ("integrity", "factory"):
        return str(graph.scope.workspace)
    return f"{graph.scope.workspace}-{graph.project}"


def _now_text():
    return datetime.now(timezone.utc).isoformat()


def _write_json(path, value):
    """Replace ``path`` atomically, so a reader sees the old or the new file."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        json.dump(value, handle, default=str)
    os.replace(temporary, path)


def _read_json(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


class ReportFiles:
    """Read-only access to published walk reports; never waits on a walk."""

    def __init__(self, directory):
        self.directory = Path(directory)
        self._lock = Lock()
        self._cache = {}

    def report_path(self, kind, key):
        return self.directory / f"{kind}-{key}.json"

    def status_path(self, kind, key):
        return self.directory / f"{kind}-{key}.status.json"

    def read(self, kind, key):
        """``(document or None, status)``. Callers copy before changing either."""
        return self._load(self.report_path(kind, key)), self._load(self.status_path(kind, key)) or {}

    def _load(self, path):
        try:
            stat = path.stat()
        except OSError:
            return None
        # Each publish replaces the file, so a new inode marks a new report even
        # when two writes land in one clock tick with the same size.
        stamp = (stat.st_ino, stat.st_mtime_ns, stat.st_size)
        with self._lock:
            cached = self._cache.get(path)
            if cached is not None and cached[0] == stamp:
                return cached[1]
        value = _read_json(path)
        if value is None:
            return None
        with self._lock:
            if path not in self._cache and len(self._cache) >= 16:
                self._cache.pop(next(iter(self._cache)))
            self._cache[path] = (stamp, value)
        return value


def observation(document, status, *, cadence, now=None):
    """Age, refresh state and failure of one background report.

    ``stale`` means no refresh has finished for two cadences. ``error`` is
    the last failed refresh, shown beside a still-served older report.
    """
    now = time.time() if now is None else now
    error = status.get("error") if status.get("state") == "failed" else None
    refreshing = status.get("state") == "running"
    if document is None:
        return dict(state="failed" if error else "warming", refreshing=refreshing, error=error)
    age = max(0.0, now - float(document.get("published") or 0))
    return dict(state="ready", refreshing=refreshing, error=error, observed_at=document.get("observed_at"),
                age_seconds=round(age, 3), stale=age >= 2 * cadence)


def install(graph):
    """Make this process read walk reports from files instead of walking.

    Serve, the worker and the Brain plane call this at start. Only a native
    runtime graph with a state root qualifies; anything else keeps its
    in-process behavior. Returns whether the files are now the source.
    """
    database, root = getattr(graph, "database", None), getattr(graph, "state_root", None)
    if database is None or root is None:
        return False
    files = ReportFiles(Path(root) / DIRECTORY)
    database.integrity_observations.source = files
    database.scoreboard_observations.source = files
    return True


def installed(graph):
    observations = getattr(getattr(graph, "database", None), "scoreboard_observations", None)
    return isinstance(getattr(observations, "source", None), ReportFiles)


# -- the reports plane (child process) --------------------------------------

def _integrity_walk(graph):
    """One background integrity refresh with this process's retained proof."""
    observations = graph.database.integrity_observations
    before = observations.reports.get(graph.scope.workspace)
    graph._integrity.observe(observations)
    after = observations.reports.get(graph.scope.workspace)
    # A held refresh publishes nothing; never re-date the older proof.
    if after is None or (before is not None and after[0] == before[0]):
        return None
    return after[1]


def _scoreboard_walk(graph):
    from .scoreboard_report import compute_native
    return compute_native(graph)


def _graphmart(name="agentos_graphmart"):
    """``tools/graphmart.py``, shipped beside the installed package, loaded once."""
    if name not in sys.modules:
        source = Path(__file__).resolve().parents[2] / "tools" / "graphmart.py"
        spec = importlib.util.spec_from_file_location(name, source)
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module  # its dataclasses resolve annotations here
        try:
            spec.loader.exec_module(module)
        except BaseException:
            del sys.modules[name]
            raise
    return sys.modules[name]


def _mart_path(root):
    return Path(root) / "analytics" / "graphmart.sqlite3"


def _failure_code(exc):
    return str(getattr(exc, "code", "") or exc or type(exc).__name__)[:200]


class RefreshFailed(Exception):
    """A factory refresh child failed; ``code`` is its error or exit status."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


def _refresh_factory(root, *, graphmart=_graphmart):
    """Build the graph mart, write today's factory report for /pulse, drop the mart.

    Runs in the refresh child, which opens everything it reads itself. The
    mart flattens all history (5 GB on the core, 2026-11-07). Keeping it
    between daily runs, or copying it for an incremental refresh, would hold
    the volume near its execution floor; /pulse reads only the report files.
    """
    from .database import budgeted
    root = Path(root)
    mart = _mart_path(root)
    mart.unlink(missing_ok=True)
    try:
        # The export reads all history; in the default interactive class a
        # statement over 5 s is cancelled (2026-11-07 23:58Z, first walk on
        # the core). The job class allows 30 s and, unlike the report class,
        # the export's closing access check outside its read snapshot.
        with budgeted("job"):
            result = graphmart().refresh_report(root, mart)
    finally:
        mart.unlink(missing_ok=True)
    build = result.get("build") or {}
    return dict(report=Path(result["json"]).name, refresh_mode=build.get("refresh_mode"),
                counts=build.get("counts"))


def _exit_with_plane():
    """Stop this refresh when its plane dies, so no refresh outlives the plane."""
    plane = multiprocessing.parent_process()
    if plane is not None:
        Thread(target=lambda: (plane.join(), os._exit(1)), name="plane-watch", daemon=True).start()


def _refresh_child(refresh, root, connection):
    """The refresh child: the state root in, a small result or error code out.

    It inherits the plane's address-space limit, priority and OOM preference
    through fork and exec; applying them again would lower its priority twice.
    """
    _exit_with_plane()
    try:
        outcome = ("ok", refresh(Path(root)))
    except Exception as exc:
        outcome = ("failed", _failure_code(exc))
    connection.send(outcome)
    connection.close()


def _note_refresh(directory, pid):
    """Name the refresh child in this plane's walk beat, so serve counts and stops it."""
    path = Path(directory) / "walk.json"
    beat = _read_json(path)
    if beat is not None and beat.get("pid") == os.getpid():
        _write_json(path, dict(beat, refresh_pid=pid))


def _factory_walk(graph, *, refresh=_refresh_factory):
    """Refresh the factory report in a fresh child; its heap exits with it.

    ``refresh`` runs in that child with the state root and returns a small
    result. A spawned child starts from a new interpreter: nothing of the
    plane's graph, connections or heap is copied into it.
    """
    root = Path(graph.state_root)
    context = multiprocessing.get_context("spawn")
    receive, send = context.Pipe(duplex=False)
    child = context.Process(target=_refresh_child, args=(refresh, str(root), send),
                            name="factory-refresh", daemon=True)
    try:
        try:
            child.start()
        finally:
            send.close()
        _note_refresh(root / DIRECTORY, child.pid)
        try:
            outcome = receive.recv()
        except EOFError:
            outcome = None
        child.join()
    finally:
        receive.close()
        if child.is_alive():
            child.kill()
            child.join()
        _mart_path(root).unlink(missing_ok=True)
    if outcome is None:
        raise RefreshFailed(f"refresh_exit_{child.exitcode}")
    if outcome[0] != "ok":
        raise RefreshFailed(outcome[1])
    return outcome[1]


WALKS = {"integrity": _integrity_walk, "scoreboard": _scoreboard_walk, "factory": _factory_walk}


def _enabled(kind):
    if kind == "factory":
        return True
    if kind == "integrity":
        from .integrity_background import background_refresh_enabled
    else:
        from .scoreboard_report import background_refresh_enabled
    return background_refresh_enabled()


class Walker:
    """Runs due walks one at a time and publishes each result as a file."""

    def __init__(self, graph, directory, *, walks=None, clock=time.time):
        self.graph, self.files, self.clock = graph, ReportFiles(directory), clock
        self.walks = walks or WALKS
        self.next_at = {}
        for kind in self.walks:
            status = _read_json(self.files.status_path(kind, walk_key(kind, graph))) or {}
            finished = float(status.get("finished") or 0)
            delay = retry_seconds(kind) if status.get("state") in ("failed", "running") else CADENCE_SECONDS[kind]
            self.next_at[kind] = finished + delay if finished else 0.0

    def run_due(self, *, enabled=_enabled):
        """Run the most overdue walk, if any; True when one ran."""
        now = self.clock()
        due = sorted((at, kind) for kind, at in self.next_at.items() if at <= now and enabled(kind))
        if not due:
            return False
        kind = due[0][1]
        ok = self.run(kind)
        self.next_at[kind] = self.clock() + (CADENCE_SECONDS[kind] if ok else retry_seconds(kind))
        return True

    def run(self, kind):
        key = walk_key(kind, self.graph)
        started = self.clock()
        self._status(kind, key, state="running", started=started)
        _write_json(self.files.directory / "walk.json", dict(
            pid=os.getpid(), kind=kind, key=key, started=started, limit_seconds=TIME_LIMIT_SECONDS[kind]))
        try:
            report = self.walks[kind](self.graph)
        except Exception as exc:
            self._status(kind, key, state="failed", started=started,
                         error=dict(code=_failure_code(exc), at=_now_text()))
            return False
        finally:
            _clear_walk(self.files.directory, os.getpid())
        if report is not None:
            _write_json(self.files.report_path(kind, key), dict(
                kind=kind, key=key, observed_at=_now_text(), published=self.clock(), report=report))
        self._status(kind, key, state="ok", started=started)
        return True

    def _status(self, kind, key, *, state, started, error=None):
        finished = None if state == "running" else self.clock()
        _write_json(self.files.status_path(kind, key), dict(
            state=state, started=started, finished=finished, error=error))


def _clear_walk(directory, pid):
    path = Path(directory) / "walk.json"
    beat = _read_json(path)
    if beat is not None and beat.get("pid") == pid:
        try:
            path.unlink()
        except OSError:
            pass


#: The factory walk peaks near 2.6 GB on the core (2026-11-07). If memory runs
#: out, the kernel should stop this plane, which serve respawns, before
#: PostgreSQL or serve itself.
OOM_SCORE_ADJ = 500


def _prefer_as_oom_victim(path="/proc/self/oom_score_adj"):
    try:
        with open(path, "w") as handle:
            handle.write(str(OOM_SCORE_ADJ))
    except OSError:
        pass


def _limit_resources():
    """A hard address-space backstop on Linux, a lower CPU priority, first OOM victim."""
    try:
        os.nice(10)
    except OSError:
        pass
    if sys.platform.startswith("linux"):
        import resource
        limit = 2 * memory_cap_bytes()
        resource.setrlimit(resource.RLIMIT_AS, (limit, limit))
        _prefer_as_oom_victim()


def run_plane(root=None, *, stop=None):
    """The reports plane: open the native graph and walk until stopped."""
    from agentos.paths import state_root
    from .blobs import BlobStore
    from .runtime import open_graph
    root = Path(root or state_root())
    _limit_resources()
    graph = open_graph(root)
    if getattr(graph, "blobs", None) is None:
        graph.blobs = BlobStore(Path(graph.runtime_config["blobs_dir"]))
    walker = Walker(graph, root / DIRECTORY)
    stop = stop or Event()
    try:
        while not stop.is_set():
            if not walker.run_due():
                stop.wait(POLL_SECONDS)
    finally:
        graph.database.close()
    return 0


# -- serve-side supervision ---------------------------------------------------

def _ps(pid, field):
    """One numeric ``ps`` field of process ``pid``, or None."""
    try:
        out = subprocess.run(["ps", "-o", f"{field}=", "-p", str(pid)], capture_output=True, text=True,
                             timeout=5, check=False).stdout.strip()
        return int(out) if out else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def child_rss(pid):
    """Resident bytes of process ``pid``, or None when the host cannot say."""
    try:
        with open(f"/proc/{pid}/statm") as handle:
            return int(handle.read().split()[1]) * os.sysconf("SC_PAGE_SIZE")
    except (OSError, ValueError, IndexError):
        pass
    kib = _ps(pid, "rss")
    return None if kib is None else kib * 1024


def parent_pid(pid):
    """Parent of process ``pid``, or None when it is gone or the host cannot say."""
    try:
        with open(f"/proc/{pid}/stat") as handle:
            return int(handle.read().rsplit(")", 1)[1].split()[1])
    except (OSError, ValueError, IndexError):
        pass
    return _ps(pid, "ppid")


def _refresh_pid(beat, plane):
    """The plane's refresh child named in its beat; a reused pid has another parent."""
    pid = (beat or {}).get("refresh_pid")
    return pid if isinstance(pid, int) and parent_pid(pid) == plane else None


def _kill(pid):
    try:
        os.kill(pid, signal.SIGKILL)
    except OSError:
        pass


def enforce(root, child, *, rss=child_rss, clock=time.time):
    """Stop the reports plane when its walk passes a limit; return the reason.

    The plane's memory includes its factory refresh child, which is stopped
    first. The killed walk's status records ``memory_cap`` or ``time_limit``;
    its last good report file is untouched and a factory mart is dropped.
    The supervisor respawns the plane.
    """
    if child is None or child.poll() is not None:
        return None
    directory = Path(root) / DIRECTORY
    beat = _read_json(directory / "walk.json")
    if beat is not None and beat.get("pid") != child.pid:
        beat = None
    refresh = _refresh_pid(beat, child.pid)
    sizes = [size for size in map(rss, (child.pid, refresh) if refresh else (child.pid,)) if size is not None]
    used = sum(sizes) if sizes else None
    reason = None
    if used is not None and used > memory_cap_bytes():
        reason = "memory_cap"
    elif beat is not None and clock() - float(beat.get("started") or 0) > float(beat.get("limit_seconds") or 0):
        reason = "time_limit"
    if reason is None:
        return None
    # While the plane lives, its unreaped refresh child keeps this pid.
    if refresh is not None:
        _kill(refresh)
    child.kill()
    try:
        child.wait(timeout=10)
    except subprocess.TimeoutExpired:
        pass
    if beat is not None and beat.get("kind") in KINDS:
        files = ReportFiles(directory)
        _write_json(files.status_path(beat["kind"], beat["key"]), dict(
            state="failed", started=beat.get("started"), finished=clock(),
            error=dict(code=reason, at=_now_text())))
        _clear_walk(directory, child.pid)
        if beat["kind"] == "factory":
            _mart_path(root).unlink(missing_ok=True)
    return reason


def main():
    return run_plane()


if __name__ == "__main__":
    raise SystemExit(main())
