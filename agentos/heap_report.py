"""Heap report and garbage-collector posture for the long-lived planes.

Two serve freezes (2026-10-06 18:57 PT at 2.2 GB RSS, 2026-10-07 11:25 PT
at 2.75 GB) had one thread inside ``gc_collect_main`` holding the GIL over a
multi-gigabyte heap while every HTTP thread waited in ``take_gil``. This
module gives the operator two things:

* ``HeapMonitor``: when a process's resident memory passes the
  ``storage.heap_report_threshold_mb`` policy, start ``tracemalloc``, let it
  observe for a short warm window, then write one report (top-30 allocation
  sites plus the sizes of the known in-process caches) to
  ``<state-root>/logs/heap-report.json`` and record one
  ``process.heap_report`` Event. At most one report per 30 minutes.
* ``apply_gc_posture``: after startup completes, ``gc.freeze()`` moves the
  startup heap out of every future collection and the oldest-generation
  threshold is raised so full collections run less often. It acts only in a
  process that ``arm_gc_posture`` marked as a real plane, so test processes
  that drive ``serve()`` or ``run_worker()`` directly keep their default GC.
"""

from __future__ import annotations

import gc
import json
import os
import subprocess
import tempfile
import threading
import time
import tracemalloc
from pathlib import Path

POLICY_KEY = "storage.heap_report_threshold_mb"
EXIT_POLICY_KEY = "storage.heap_exit_mb"
REPORT_FILENAME = "heap-report.json"
REPORT_SCHEMA = "agentos.heap-report.v1"
EVENT_KIND = "process.heap_report"
REPORT_FLOOR_SECONDS = 30 * 60.0
TRACE_WARM_SECONDS = 60.0
SAMPLE_SECONDS = 30.0
TOP_SITES = 30
GENERATION2_FLOOR = 100

_GC_LOCK = threading.Lock()
_GC_STATE = {"armed": False, "applied": None}


def rss_bytes() -> int | None:
    """Current resident set size, or None when the host cannot say."""
    try:
        with open("/proc/self/statm") as handle:
            return int(handle.read().split()[1]) * os.sysconf("SC_PAGE_SIZE")
    except (OSError, ValueError, IndexError):
        pass
    try:
        out = subprocess.run(["ps", "-o", "rss=", "-p", str(os.getpid())],
                             capture_output=True, text=True, timeout=5, check=False).stdout.strip()
        return int(out) * 1024 if out else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def arm_gc_posture() -> None:
    """Mark this process as a real plane (serve, worker, brain)."""
    with _GC_LOCK:
        _GC_STATE["armed"] = True


def reset_gc_posture_for_tests() -> None:
    with _GC_LOCK:
        _GC_STATE["armed"] = False
        _GC_STATE["applied"] = None


def apply_gc_posture(*, generation2_floor: int = GENERATION2_FLOOR) -> dict:
    """Freeze the startup heap and relax full collections, once per process."""
    with _GC_LOCK:
        if not _GC_STATE["armed"]:
            return {"applied": False, "reason": "not_armed"}
        if _GC_STATE["applied"] is not None:
            return {**_GC_STATE["applied"], "repeated": True}
        gc.collect()
        gc.freeze()
        before = gc.get_threshold()
        generation2 = max(before[2] * 10, generation2_floor) if before[2] else before[2]
        gc.set_threshold(before[0], before[1], generation2)
        _GC_STATE["applied"] = {"applied": True, "frozen": gc.get_freeze_count(),
                                "threshold_before": list(before),
                                "threshold_after": list(gc.get_threshold())}
        return dict(_GC_STATE["applied"])


def known_cache_sizes(service) -> dict:
    """Sizes of the per-process caches a heap report should name."""
    sizes: dict = {}
    database = getattr(getattr(service, "graph", None), "database", None)
    work = getattr(database, "work_observations", None)
    if work is not None:
        entries = getattr(work, "entries", {}) or {}
        sizes["work_observations"] = {
            "projects": len(entries),
            "versions": sum(len(entry.get("versions", {})) for entry in entries.values()),
            "records": sum(len(result[0]) for entry in entries.values()
                           for result in entry.get("versions", {}).values()
                           if isinstance(result, tuple) and result),
        }
    for name in ("usage_observations", "scoreboard_observations"):
        cache = getattr(database, name, None)
        if cache is not None:
            sizes[name] = {"entries": len(getattr(cache, "entries", {}) or {})}
    show_cache = getattr(service, "_mission_show_cache", None)
    if isinstance(show_cache, dict):
        sizes["mission_show_cache"] = {"entries": len(show_cache)}
    from . import flight_recorder
    sizes["flight_recorders"] = {"roots": len(flight_recorder._RECORDERS)}
    return sizes


class HeapMonitor:
    """Threshold-triggered heap report, rate limited to one per 30 minutes."""

    def __init__(self, state_root, graph=None, *, role: str, caches=None,
                 rss_reader=rss_bytes, clock=time.monotonic, wall=time.time,
                 threshold_mb: int | None = None, tracer=tracemalloc,
                 floor_seconds: float = REPORT_FLOOR_SECONDS,
                 warm_seconds: float = TRACE_WARM_SECONDS,
                 sample_seconds: float = SAMPLE_SECONDS, exit_mb: int | None = None,
                 exiter=os._exit) -> None:
        self.state_root, self.graph, self.role, self.caches = state_root, graph, role, caches
        # Above exit_mb the process writes its report and exits for the
        # supervisor to respawn: the hosted core hit 41 MB free twice on
        # 2026-10-13 and only an external guard script saved it.
        self.exit_mb, self.exiter = exit_mb, exiter
        self.rss_reader, self.clock, self.wall, self.tracer = rss_reader, clock, wall, tracer
        self.threshold_mb = threshold_mb
        self.floor_seconds, self.warm_seconds, self.sample_seconds = floor_seconds, warm_seconds, sample_seconds
        self._next_sample_at = 0.0
        self._tracing_since: float | None = None
        self._last_report_at: float | None = None
        self.last_rss: int | None = None

    def threshold_bytes(self) -> int:
        if self.threshold_mb is None:
            from . import policy
            return policy.get_int(POLICY_KEY) * 1024 * 1024
        return int(self.threshold_mb) * 1024 * 1024

    def exit_bytes(self) -> int:
        """0 means no exit ceiling."""
        if self.exit_mb is None:
            from . import policy
            try:
                return policy.get_int(EXIT_POLICY_KEY) * 1024 * 1024
            except Exception:
                return 0
        return int(self.exit_mb) * 1024 * 1024

    def _exit_if_over_ceiling(self, rss: int, now: float, *, light: bool = False) -> None:
        ceiling = self.exit_bytes()
        if ceiling <= 0 or rss < ceiling:
            return
        if light:
            # The full report walks every object and writes the graph; on a
            # multi-gigabyte heap the OOM killer won that race (2026-11-14,
            # Brain at 4.9 GB with no report). Write a few facts and exit.
            try:
                self._write({"schema": REPORT_SCHEMA, "role": self.role, "pid": os.getpid(),
                             "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self.wall())),
                             "rss_bytes": rss, "exit_bytes": ceiling, "light": True,
                             "threads": sorted(thread.name for thread in threading.enumerate())})
            except Exception:
                pass
            self.exiter(3)
            return
        try:
            if not self.tracer.is_tracing():
                self.tracer.start()
            window = now - self._tracing_since if self._tracing_since is not None else 0.0
            self._report(rss, window)
        except Exception:
            pass
        self.exiter(3)

    def watch_ceiling(self, stop: threading.Event, *, interval: float = 2.0) -> threading.Thread:
        """Check the exit ceiling on its own daemon thread.

        The plane loops that call ``tick`` also read the database, and those
        reads block for minutes under load. The Brain grew to 4.4 GB past its
        3 GB ceiling while its heartbeat loop waited, and the kernel's OOM
        killer stopped it instead (2026-11-14). This thread only reads RSS.
        """
        def loop() -> None:
            # Poll is_set rather than wait on the plane's stop event, so the
            # plane loop keeps sole use of its waits.
            while not stop.is_set():
                time.sleep(interval)
                rss = self.rss_reader()
                if rss is not None:
                    self._exit_if_over_ceiling(rss, self.clock(), light=True)

        thread = threading.Thread(target=loop, name="heap-ceiling", daemon=True)
        thread.start()
        return thread

    def _stop_tracing(self) -> None:
        if self._tracing_since is not None:
            self._tracing_since = None
            if self.tracer.is_tracing():
                self.tracer.stop()

    def tick(self) -> dict | None:
        """Sample at most every ``sample_seconds``; return the report when written."""
        now = self.clock()
        if now < self._next_sample_at:
            return None
        self._next_sample_at = now + self.sample_seconds
        rss = self.rss_reader()
        self.last_rss = rss
        if rss is not None:
            self._exit_if_over_ceiling(rss, now)
        if rss is None or rss < self.threshold_bytes():
            self._stop_tracing()
            return None
        if self._last_report_at is not None and now - self._last_report_at < self.floor_seconds:
            return None
        if self._tracing_since is None:
            if not self.tracer.is_tracing():
                self.tracer.start()
            self._tracing_since = now
            return None
        if now - self._tracing_since < self.warm_seconds:
            return None
        report = self._report(rss, now - self._tracing_since)
        self._stop_tracing()
        self._last_report_at = now
        return report

    def _write(self, report: dict) -> Path:
        path = Path(self.state_root) / "logs" / REPORT_FILENAME
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, temp = tempfile.mkstemp(dir=path.parent.as_posix(), prefix=".heap-report-")
        try:
            with os.fdopen(fd, "w") as handle:
                json.dump(report, handle, indent=1)
            os.replace(temp, path)
        except BaseException:
            try:
                os.unlink(temp)
            except OSError:
                pass
            raise
        return path

    def _report(self, rss: int, window: float) -> dict:
        snapshot = self.tracer.take_snapshot()
        traced_current, traced_peak = self.tracer.get_traced_memory()
        top = [{"file": stat.traceback[0].filename, "line": stat.traceback[0].lineno,
                "size_bytes": stat.size, "count": stat.count}
               for stat in snapshot.statistics("lineno")[:TOP_SITES]]
        try:
            caches = self.caches() if self.caches is not None else {}
        except Exception as exc:
            caches = {"error": f"{type(exc).__name__}: {exc}"[:200]}
        report = {
            "schema": REPORT_SCHEMA, "role": self.role, "pid": os.getpid(),
            "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self.wall())),
            "rss_bytes": rss, "threshold_bytes": self.threshold_bytes(),
            "tracemalloc": {"window_seconds": round(window, 1), "traced_current_bytes": traced_current,
                            "traced_peak_bytes": traced_peak, "top": top},
            "caches": caches,
            "gc": {"counts": list(gc.get_count()), "thresholds": list(gc.get_threshold()),
                   "frozen": gc.get_freeze_count(), "tracked_objects": len(gc.get_objects())},
            "threads": {"count": threading.active_count(),
                        "names": sorted(thread.name for thread in threading.enumerate())},
        }
        path = self._write(report)
        if self.graph is not None:
            try:
                self.graph.put_node("Event", {
                    "kind": EVENT_KIND, "at": report["at"], "role": self.role, "pid": report["pid"],
                    "rss_mb": rss // (1024 * 1024), "threshold_mb": report["threshold_bytes"] // (1024 * 1024),
                    "report_path": str(path), "thread_count": report["threads"]["count"],
                    "top": top[:5], "caches": caches,
                }, {"creator": "agentos"})
            except Exception:
                # The file is the durable record; a graph hiccup must not end the supervisor.
                pass
        return report
