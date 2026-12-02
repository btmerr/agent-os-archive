"""A per-process write budget for background work on the core (idea 01M5X3C2NS).

On 2026-10-26 the infra watchdog wrote about 105 MB/s to the data volume for
15 s of every 90 s; IO pressure stalled every PostgreSQL commit and the
cockpit's reads failed first. Nothing limited what a background job could
write. A background unit of work (a watchdog snapshot, a report export) now
asks ``admit`` first: when this process wrote more than the policy budget
in the last minute, the unit is skipped with ``background.write_budget_exceeded``
instead of adding to the pressure. Linux only (``/proc/self/io``); elsewhere
the meter reads nothing and every unit is admitted.
"""

from __future__ import annotations

import threading
import time
from collections import deque

POLICY_KEY = "background.write_budget_mb_per_minute"
EXCEEDED = "background.write_budget_exceeded"
WINDOW_SECONDS = 60.0
PROC_IO = "/proc/self/io"

_lock = threading.Lock()
_samples: deque = deque()  # (monotonic time, cumulative write_bytes)


def process_write_bytes(path=PROC_IO):
    """Cumulative bytes this process caused to be written, or None off Linux."""
    try:
        with open(path) as stream:
            for line in stream:
                if line.startswith("write_bytes:"):
                    return int(line.split(":", 1)[1])
    except (OSError, ValueError):
        return None
    return None


def written_last_minute(*, now=None, read=process_write_bytes):
    """Bytes written in the last minute, from samples this process took; None when unmeasurable."""
    now = time.monotonic() if now is None else now
    current = read()
    if current is None:
        return None
    with _lock:
        _samples.append((now, current))
        while len(_samples) > 1 and now - _samples[1][0] >= WINDOW_SECONDS:
            _samples.popleft()
        oldest = _samples[0][1]
    return max(0, current - oldest)


def budget_bytes():
    from agentos import policy as policy_api
    return policy_api.get_int(POLICY_KEY) * 1024 * 1024


def admit(*, now=None, read=process_write_bytes, budget=None):
    """None when the unit may run, else the typed reason it is skipped."""
    written = written_last_minute(now=now, read=read)
    limit = budget_bytes() if budget is None else budget
    if written is not None and written > limit:
        return f"{EXCEEDED}: {written // (1024 * 1024)} MB in the last minute, budget {limit // (1024 * 1024)} MB"
    return None


def reset():
    """Forget the samples (tests)."""
    with _lock:
        _samples.clear()
