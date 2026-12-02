"""Cross-process landing mutex: one writer to a repository's main at a time.

Five independent writers land commits on main — the serve process's mission
merges, the deployer's drift re-record push, the fastlane operator verbs,
the operator toll landing, and interactive sessions — and until this module
only the first had any lock, and that one was process-local. This mutex is
the shared layer: every landing path acquires the same per-repo-identity
flock before composing against main, so main cannot move underneath a
landing in progress.

Truth model: the fcntl flock is the ONLY truth — the OS releases it when
the holding process exits, even by SIGKILL, and every main mutation any
holder performs is one atomic server-side ref update, so a dead holder
never leaves a torn main. The JSON record inside the lock file is narrative
(who held it, since when) and may be stale after a crash; ``probe`` decides
held-ness with a fresh-fd non-blocking flock attempt, never the record.

Lock files are NEVER unlinked: unlink-and-recreate lets two processes hold
flocks on different inodes of the same path and both believe they won.

Lock ordering (invariant): a holder of the continuous-deploy transaction
flock (agentos/deploy.py) may acquire a landing lock; nothing holding a
landing lock ever acquires the deploy flock. Inside the serve process the
per-repo threading.RLock is always outer and the flock inner
(``LandingMutex`` enforces this). No operation acquires two landing locks.

The lock serializes only writers that share a state root; in production
every writer uses the canonical state root. A writer pointed at a divergent
root degrades to the pre-landing behavior (git push race), never worse.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field
import errno
import fcntl
import hashlib
import json
import os
from pathlib import Path
import socket
import time

from .repo_identity import (
    ALIAS_MAP_FILENAME,
    RepositoryIdentityError,
    resolve_repository_identity,
)

LANDING_DIR_NAME = "landing"
OWNER_KINDS = ("mission", "deploy_drift", "operator", "interactive")
DEFAULT_OPERATOR_TIMEOUT_SECONDS = 300.0
POLL_INTERVAL_SECONDS = 0.5
#: flock contention; every other OSError from LOCK_NB is a real error and
#: must surface, never masquerade as "busy" (phantom-holder diagnostics).
_BUSY_ERRNOS = frozenset({errno.EAGAIN, errno.EWOULDBLOCK})


class LandingBusy(RuntimeError):
    """The landing lock could not be acquired in time.

    ``holder`` carries the probed lock state (see ``probe``) so callers can
    name who holds it.
    """

    def __init__(self, identity: str, holder: dict | None = None) -> None:
        super().__init__(f"landing lock busy: {identity}")
        self.identity = identity
        self.holder = holder or {}


def lock_path(state_root: Path, identity: str) -> Path:
    digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:16]
    return Path(state_root) / LANDING_DIR_NAME / f"{digest}.lock"


def repository_identity_for_root(
    root: str | Path, state_root: Path,
) -> str:
    """The landing identity for a checkout: the canonical repository
    identity, or a per-path refusal key when it cannot be resolved (an
    unresolvable checkout could not have safely landed anyway)."""
    try:
        return resolve_repository_identity(
            root, alias_map_path=Path(state_root) / ALIAS_MAP_FILENAME)
    except RepositoryIdentityError:
        return f"!unresolved:{Path(root).resolve().as_posix()}"


@dataclass
class LandingHandle:
    identity: str
    path: Path
    owner: dict
    _file: object = field(repr=False)
    _released: bool = field(default=False, repr=False)

    def release(self) -> None:
        if self._released:
            return
        self._released = True
        try:
            fcntl.flock(self._file.fileno(), fcntl.LOCK_UN)
        finally:
            self._file.close()


def _open_lock_file(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    # "a+" creates without truncating; the file is never unlinked, so every
    # process flocks the same inode.
    return open(path, "a+", encoding="utf-8")


def acquire(
    identity: str, *, state_root: Path, owner: dict,
    blocking: bool = False, timeout: float | None = None,
) -> LandingHandle | None:
    """Take the landing lock, or return None when busy (non-blocking) or
    when the deadline expires (blocking)."""
    kind = str((owner or {}).get("kind") or "")
    if kind not in OWNER_KINDS:
        raise ValueError(f"landing owner kind must be one of {OWNER_KINDS}")
    path = lock_path(Path(state_root), identity)
    handle_file = _open_lock_file(path)
    deadline = (time.monotonic()
                + (DEFAULT_OPERATOR_TIMEOUT_SECONDS
                   if timeout is None else float(timeout)))
    try:
        while True:
            try:
                fcntl.flock(handle_file.fileno(),
                            fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as exc:
                if exc.errno not in _BUSY_ERRNOS:
                    raise
                if not blocking or time.monotonic() >= deadline:
                    handle_file.close()
                    return None
                time.sleep(POLL_INTERVAL_SECONDS)
    except BaseException:
        handle_file.close()
        raise
    record = {
        **dict(owner),
        "identity": identity,
        "pid": os.getpid(),
        "hostname": socket.gethostname(),
        "acquired_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    try:
        handle_file.seek(0)
        handle_file.truncate()
        handle_file.write(json.dumps(record, sort_keys=True))
        handle_file.flush()
        os.fsync(handle_file.fileno())
    except OSError:
        pass  # the narrative is best-effort; the flock is already held
    return LandingHandle(identity=identity, path=path, owner=record,
                         _file=handle_file)


@contextmanager
def held(
    identity: str, *, state_root: Path, owner: dict,
    blocking: bool = True, timeout: float | None = None,
):
    handle = acquire(identity, state_root=state_root, owner=owner,
                     blocking=blocking, timeout=timeout)
    if handle is None:
        raise LandingBusy(identity, probe(Path(state_root), identity))
    try:
        yield handle
    finally:
        handle.release()


def _probe_file(path: Path) -> tuple[bool, dict | None, str | None]:
    """(held, record, error) for one lock file — flock truth on a fresh
    fd; only EWOULDBLOCK/EAGAIN means held, anything else is an error."""
    held = False
    try:
        with open(path, "a+", encoding="utf-8",
                  errors="replace") as probe_file:
            try:
                fcntl.flock(probe_file.fileno(),
                            fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(probe_file.fileno(), fcntl.LOCK_UN)
            except OSError as exc:
                if exc.errno not in _BUSY_ERRNOS:
                    return False, None, f"flock: {exc}"[:160]
                held = True
            probe_file.seek(0)
            raw = probe_file.read()
    except OSError as exc:
        return False, None, str(exc)[:160]
    try:
        record = json.loads(raw) if raw.strip() else None
    except ValueError:
        record = None
    if not isinstance(record, dict):
        record = None
    return held, record, None


def _row(held: bool, record: dict | None) -> dict:
    row = {"held": held, "record": record,
           "record_stale": bool(record is not None and not held)}
    pid = (record or {}).get("pid")
    if isinstance(pid, int):
        row["owner_pid_alive"] = _pid_alive(pid)
    return row


def probe(state_root: Path, identity: str) -> dict:
    """Held-ness by a fresh-fd non-blocking flock attempt; the stored
    record is reported as the live holder (held) or the last holder
    (free, ``record_stale``)."""
    path = lock_path(Path(state_root), identity)
    if not path.is_file():
        return {"identity": identity, "held": False, "record": None,
                "record_stale": False}
    held, record, error = _probe_file(path)
    if error is not None:
        return {"identity": identity, "held": False, "record": None,
                "record_stale": False, "error": error}
    return {"identity": identity, **_row(held, record)}


def status(state_root: Path) -> list[dict]:
    """Probe every landing lock under the state root; never raises.

    Each file is probed directly (never by recomputing its identity), so
    a lock whose narrative record was lost still reports its true
    held-ness."""
    landing_dir = Path(state_root) / LANDING_DIR_NAME
    rows: list[dict] = []
    if not landing_dir.is_dir():
        return rows
    for path in sorted(landing_dir.glob("*.lock")):
        held, record, error = _probe_file(path)
        if error is not None:
            rows.append({"path": path.as_posix(), "error": error})
            continue
        identity = str((record or {}).get("identity") or path.stem)
        rows.append({"identity": identity, **_row(held, record),
                     "path": path.as_posix()})
    return rows


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


class LandingMutex:
    """Drop-in for the per-repo ``threading.RLock``: same
    acquire(blocking)/release surface and reentrancy, plus the
    cross-process flock, taken on the 0->1 depth transition only."""

    def __init__(self, identity: str, state_root: Path,
                 owner: dict | None = None) -> None:
        import threading

        self._identity = identity
        self._state_root = Path(state_root)
        self._owner = dict(owner or {"kind": "mission"})
        self._local = threading.RLock()
        self._depth = 0
        self._handle: LandingHandle | None = None

    def acquire(self, blocking: bool = True,
                timeout: float | None = None) -> bool:
        if blocking:
            # Forward the caller's deadline to the RLock too, so the total
            # wait cannot exceed it by an unbounded thread wait.
            acquired = self._local.acquire(
                timeout=-1 if timeout is None else float(timeout))
        else:
            acquired = self._local.acquire(blocking=False)
        if not acquired:
            return False
        if self._depth == 0:
            try:
                handle = acquire(
                    self._identity, state_root=self._state_root,
                    owner=self._owner, blocking=blocking, timeout=timeout)
            except BaseException:
                # Never leak the RLock: a raising flock acquire would
                # otherwise wedge every later waiter for this repo.
                self._local.release()
                raise
            if handle is None:
                self._local.release()
                return False
            self._handle = handle
        self._depth += 1
        return True

    def release(self) -> None:
        if self._depth <= 0:
            raise RuntimeError("release of un-acquired LandingMutex")
        if self._depth == 1 and self._handle is not None:
            self._handle.release()
            self._handle = None
        self._depth -= 1
        self._local.release()

    def __enter__(self) -> "LandingMutex":
        # A with-statement must never run its body unlocked: a flock
        # timeout raises instead of silently proceeding (the old RLock's
        # __enter__ could not fail, so call sites never checked).
        if not self.acquire():
            raise LandingBusy(
                self._identity, probe(self._state_root, self._identity))
        return self

    def __exit__(self, *exc_info) -> None:
        self.release()
