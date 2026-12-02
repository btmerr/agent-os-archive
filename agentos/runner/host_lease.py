"""One sandboxed identity per Fly Machine: a cross-process host lease.

The worker's egress table is keyed by its run uid, so a second Oracle turn
or run on the same Machine is refused there after a 30 s wait
(``egress.linux_identity_busy``; planning turns and Build runs were lost that
way on 2026-10-24). This lease serializes turns and runs per host across the
serve and brain processes with ``flock`` on a file under the state root, so
the second one waits on the core instead of dying on the Machine. The lease
dies with its holder's descriptor: a crashed process never leaves a stale one.
"""
from __future__ import annotations

import fcntl
import os
from pathlib import Path
import time
from typing import Callable

HOST_LEASE_DIRNAME = "fly-host-leases"
TURN_LEASE_WAIT_SECONDS = 1500.0   # a long planning turn
LAUNCH_LEASE_WAIT_SECONDS = 60.0


class HostLease:
    """An exclusive, cross-process lease on one Fly host's Machine."""

    def __init__(self, state_root, host_name: str, *,
                 monotonic: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        self.path = Path(state_root) / HOST_LEASE_DIRNAME / f"{host_name}.lock"
        self._monotonic, self._sleep = monotonic, sleep
        self._descriptor: int | None = None

    def acquire(self, wait_seconds: float, *, poll_seconds: float = 0.5) -> bool:
        """Hold the lease, waiting up to ``wait_seconds`` for the holder to let go."""
        if self._descriptor is not None:
            return True
        self.path.parent.mkdir(parents=True, exist_ok=True)
        descriptor = os.open(self.path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        deadline = self._monotonic() + max(0.0, float(wait_seconds))
        while True:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                if self._monotonic() >= deadline:
                    os.close(descriptor)
                    return False
                self._sleep(poll_seconds)
                continue
            self._descriptor = descriptor
            return True

    def release(self) -> None:
        if self._descriptor is None:
            return
        try:
            fcntl.flock(self._descriptor, fcntl.LOCK_UN)
        finally:
            os.close(self._descriptor)
            self._descriptor = None

    @property
    def held_by_me(self) -> bool:
        return self._descriptor is not None

    @classmethod
    def held(cls, state_root, host_name: str) -> bool:
        """Whether any process currently holds this host's lease."""
        lease = cls(state_root, host_name)
        if not lease.path.exists():
            return False
        if lease.acquire(0.0):
            lease.release()
            return False
        return True
