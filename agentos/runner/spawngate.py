"""Cross-process serialization for auth-refresh-sensitive engine spawns."""

from __future__ import annotations

import fcntl
import os
from pathlib import Path
import time
from typing import Callable, TypeVar


T = TypeVar("T")


def gated_spawn(
    *, state_root: Path, engine_id: str, gap_seconds: float,
    spawn: Callable[[], T],
) -> tuple[T, float]:
    """Run ``spawn`` under an engine lock and return its result and gate wait.

    The lock file also holds the last successful launch's monotonic timestamp.
    A failed open, lock, or callback propagates; callbacks are never retried or
    run outside the critical section.
    """
    gate_dir = state_root / "spawn-gates"
    gate_dir.mkdir(parents=True, exist_ok=True)
    gate_path = gate_dir / f"{engine_id}.lock"
    gate_path.touch(exist_ok=True)
    waiting_since = time.monotonic()
    with gate_path.open("r+", encoding="ascii") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        lock_file.seek(0)
        raw = lock_file.readline().strip()
        last_spawn = float(raw) if raw else None
        if last_spawn is not None:
            remaining = gap_seconds - (time.monotonic() - last_spawn)
            if remaining > 0:
                time.sleep(remaining)
        launch_timestamp = time.monotonic()
        gate_wait = launch_timestamp - waiting_since
        result = spawn()
        try:
            lock_file.seek(0)
            lock_file.write(f"{launch_timestamp:.9f}\n")
            lock_file.flush()
            # Ensure the timestamp is durable before another process gets the lock.
            os.fsync(lock_file.fileno())
            # Truncate only after the replacement record is durable. Readers use
            # the first line, so even a truncate failure leaves the new timestamp.
            lock_file.truncate()
        except BaseException:
            # A successful spawn must remain protected even if its timestamp
            # cannot be persisted. Hold the lock until its gap has elapsed.
            remaining = gap_seconds - (time.monotonic() - launch_timestamp)
            if remaining > 0:
                time.sleep(remaining)
            raise
        return result, gate_wait
