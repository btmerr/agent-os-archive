"""Canonical state root and its process-wide confidentiality boundary."""

from __future__ import annotations

import errno
import os
from pathlib import Path
import stat

STATE_ROOT_ENV = "AGENTOS_STATE_ROOT"
SERVICE_UMASK = 0o077
DIRECTORY_MODE = 0o700
FILE_MODE = 0o600


class StatePermissionsError(RuntimeError):
    """The state root could not be opened without crossing a symlink."""


def enforce_service_umask() -> None:
    """Make every subsequently created service object owner-only."""
    os.umask(SERVICE_UMASK)


# Every long-lived Agent OS process imports this module. Establish the boundary
# before SQLite, executor, Oracle, backup, or mirror writers can create data.
enforce_service_umask()


def state_root() -> Path:
    override = os.environ.get(STATE_ROOT_ENV)
    if override:
        return Path(override).expanduser()
    return Path.home() / ".local" / "state" / "agent-os-v1"


def ensure_state_root(root: Path | None = None) -> Path:
    """Create a real, owner-only state root and reject a symlinked root."""
    enforce_service_umask()
    target = state_root() if root is None else Path(root)
    try:
        target.mkdir(parents=True, exist_ok=True, mode=DIRECTORY_MODE)
        descriptor = os.open(
            target,
            os.O_RDONLY
            | getattr(os, "O_DIRECTORY", 0)
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_CLOEXEC", 0),
        )
    except OSError as exc:
        raise StatePermissionsError(
            f"state root must be a real directory: {target}"
        ) from exc
    try:
        if not stat.S_ISDIR(os.fstat(descriptor).st_mode):
            raise StatePermissionsError(
                f"state root must be a real directory: {target}")
    finally:
        os.close(descriptor)
    return target


def worktrees_root() -> Path:
    return ensure_state_root() / "worktrees"


def runs_root() -> Path:
    return ensure_state_root() / "runs"


def _mode_text(mode: int) -> str:
    return f"{stat.S_IMODE(mode):04o}"


def _desired_mode(mode: int, *, directory: bool) -> int:
    if directory:
        return DIRECTORY_MODE
    # Repository worktrees can contain executable files. Preserve that owner
    # capability while removing every group/other and special bit; state data
    # files normalize to 0600.
    return DIRECTORY_MODE if stat.S_IMODE(mode) & stat.S_IXUSR else FILE_MODE


def audit_state_permissions(
    root: Path | None = None, *, repair: bool = False,
) -> dict[str, object]:
    """Audit or repair state modes without following any symlink.

    Traversal is anchored to open directory descriptors. Every object whose
    mode can be changed is opened with ``O_NOFOLLOW`` and inspected with
    ``fstat``; symlinks and objects that cannot be safely opened are reported
    as refused and never dereferenced.
    """
    target = state_root() if root is None else Path(root)
    action = "repair" if repair else "audit"
    observed: list[dict[str, object]] = []
    changed: list[dict[str, object]] = []
    refused: list[dict[str, object]] = []
    # A symlink is never a permission defect: macOS has no lchmod, and the
    # target's own modes are governed where the target lives. Every checkout
    # carries a legitimate CLAUDE.md -> AGENTS.md link, so counting these as
    # refusals left `ok` permanently false with zero findings and would have
    # trained the operator to ignore the doctor finding entirely.
    skipped_symlinks: list[dict[str, object]] = []
    remaining: list[dict[str, object]] = []
    checked = 0

    try:
        root_lstat = target.lstat()
    except FileNotFoundError:
        return {
            "root": target.as_posix(),
            "action": action,
            "exists": False,
            "ok": True,
            "checked": 0,
            "observed": [],
            "changed": [],
            "findings": [],
            "refused": [],
        }
    except OSError as exc:
        refusal = {
            "path": ".",
            "kind": "unopenable",
            "error": f"{type(exc).__name__}: {exc}",
        }
        return {
            "root": target.as_posix(),
            "action": action,
            "exists": True,
            "ok": False,
            "checked": 0,
            "observed": [],
            "changed": [],
            "findings": [],
            "refused": [refusal],
        }
    if stat.S_ISLNK(root_lstat.st_mode):
        refusal = {"path": ".", "kind": "symlink", "error": "refused"}
        return {
            "root": target.as_posix(),
            "action": action,
            "exists": True,
            "ok": False,
            "checked": 0,
            "observed": [],
            "changed": [],
            "findings": [],
            "refused": [refusal],
        }

    open_flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    directory_flags = open_flags | getattr(os, "O_DIRECTORY", 0)

    def refusal(path: str, kind: str, exc: OSError | None = None) -> None:
        row: dict[str, object] = {"path": path, "kind": kind}
        row["error"] = (
            f"{type(exc).__name__}: {exc}" if exc is not None else "refused")
        refused.append(row)

    def inspect(descriptor: int, relative: str, *, directory: bool) -> None:
        nonlocal checked
        checked += 1
        current = os.fstat(descriptor).st_mode
        desired = _desired_mode(current, directory=directory)
        actual_bits = stat.S_IMODE(current)
        if actual_bits == desired:
            return
        finding = {
            "path": relative,
            "kind": "directory" if directory else "file",
            "mode": _mode_text(current),
            "required_mode": f"{desired:04o}",
        }
        observed.append(finding)
        if repair:
            try:
                os.fchmod(descriptor, desired)
            except OSError as exc:
                failed = dict(finding)
                failed["error"] = f"{type(exc).__name__}: {exc}"
                remaining.append(failed)
                return
            repaired = os.fstat(descriptor).st_mode
            if stat.S_IMODE(repaired) == desired:
                changed.append({
                    "path": relative,
                    "kind": finding["kind"],
                    "from": finding["mode"],
                    "to": f"{desired:04o}",
                })
                return
            failed = dict(finding)
            failed["mode"] = _mode_text(repaired)
            remaining.append(failed)
        else:
            remaining.append(finding)

    def walk(directory_fd: int, relative: str) -> None:
        try:
            names = sorted(os.listdir(directory_fd))
        except OSError as exc:
            refusal(relative, "unreadable_directory", exc)
            return
        for name in names:
            child_relative = name if relative == "." else f"{relative}/{name}"
            try:
                child_lstat = os.stat(
                    name, dir_fd=directory_fd, follow_symlinks=False)
            except OSError as exc:
                refusal(child_relative, "unstatable", exc)
                continue
            if stat.S_ISLNK(child_lstat.st_mode):
                skipped_symlinks.append(
                    {"path": child_relative, "kind": "symlink"})
                continue
            is_directory = stat.S_ISDIR(child_lstat.st_mode)
            if not (is_directory or stat.S_ISREG(child_lstat.st_mode)):
                refusal(child_relative, "unsupported")
                continue
            try:
                child_fd = os.open(
                    name,
                    directory_flags if is_directory else open_flags,
                    dir_fd=directory_fd,
                )
            except OSError as exc:
                # ELOOP is the expected result if an attacker swapped the
                # entry for a symlink between lstat and open.
                kind = "symlink" if exc.errno == errno.ELOOP else "unopenable"
                refusal(child_relative, kind, exc)
                continue
            try:
                opened = os.fstat(child_fd).st_mode
                if is_directory != stat.S_ISDIR(opened):
                    refusal(child_relative, "changed_during_audit")
                    continue
                inspect(child_fd, child_relative, directory=is_directory)
                if is_directory:
                    walk(child_fd, child_relative)
            finally:
                os.close(child_fd)

    try:
        root_fd = os.open(target, directory_flags)
    except OSError as exc:
        refusal(".", "unopenable", exc)
    else:
        try:
            inspect(root_fd, ".", directory=True)
            walk(root_fd, ".")
        finally:
            os.close(root_fd)

    return {
        "root": target.as_posix(),
        "action": action,
        "exists": True,
        "ok": not remaining and not refused,
        "checked": checked,
        "observed": observed,
        "changed": changed,
        "findings": remaining,
        "refused": refused,
        "skipped_symlinks": skipped_symlinks,
    }
