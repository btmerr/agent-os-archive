"""Engine credential files: where an adapter reads a key or token, and how a
Fly worker puts one there.

Three engines take a credential that is not a device login: claude (the
subscription token from ``claude setup-token``), grok (an xAI key) and
opencode (an OpenCode Zen key). Each adapter reads its credential from one
owner-only file and passes it to the engine run in the environment. On the
Mac the file is in the Agent OS state root. On a Fly worker it is in the run
user's own state root on the volume, ``/data/home/.local/state/agent-os-v1``.

On a worker the owner stages the credential as a Fly app secret, so it
arrives in the Machine's environment. At boot the image's entrypoint runs
``python3 -I -B -m agentos.runner.engine_credentials -- <command>`` as root.
That moves only this engine's secret into its file (owned by the run user,
mode 0600), drops every engine secret from the environment, and then
replaces itself with the command. The value is never on an argv, in a log
line, or in an error message; errors name the path only.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import os
from pathlib import Path
import pwd
import stat
import sys

from ..paths import state_root

#: Engine -> (Fly app secret name, credential file name). The secret name is
#: also the environment variable the engine CLI reads.
ENGINE_SECRETS: Mapping[str, tuple[str, str]] = {
    "claude": ("CLAUDE_CODE_OAUTH_TOKEN", "claude-oauth-token"),
    "grok": ("XAI_API_KEY", "xai-api-key"),
    "opencode": ("OPENCODE_API_KEY", "opencode-api-key"),
}
SECRET_NAMES = tuple(name for name, _ in ENGINE_SECRETS.values())
#: The run user's credential directory, relative to its home: its own default
#: state root (``paths.state_root`` with that HOME).
WORKER_CREDENTIAL_DIR = Path(".local") / "state" / "agent-os-v1"
ENGINE_ENV = "AGENTOS_EXEC_ENGINE"
_DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


def _on_linux() -> bool:
    return sys.platform.startswith("linux")


def worker_home() -> Path | None:
    """The run user's home when this process is a Fly worker's run user.

    It comes from the password database, not from ``HOME``, so the path does
    not depend on the environment of the process that imported an adapter.
    """
    if not _on_linux():
        return None
    from .linux_sandbox import WORKER_USER
    try:
        entry = pwd.getpwuid(os.getuid())
    except KeyError:
        return None
    return Path(entry.pw_dir) if entry.pw_name == WORKER_USER else None


def credential_path(filename: str, state_root_path: Path | None = None) -> Path:
    """Where an adapter reads ``filename``: the worker path on a worker,
    else the given or default Agent OS state root."""
    home = worker_home()
    if home is not None:
        return home / WORKER_CREDENTIAL_DIR / filename
    return (Path(state_root_path) if state_root_path else state_root()) / filename


def read_credential(path: Path, label: str) -> str | None:
    """Read an optional owner-only credential file; ``None`` when absent or blank.

    The file must be a regular file (never a symlink), owned by this user,
    with mode 0600, and valid UTF-8. A refusal names the path, never the value.
    """
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise RuntimeError(f"{label} is not safely readable: {path} ({exc})") from None
    try:
        metadata = os.fstat(fd)
        if not stat.S_ISREG(metadata.st_mode):
            raise RuntimeError(f"{label} must be a regular file: {path}")
        if metadata.st_uid != os.getuid():
            raise RuntimeError(f"{label} must be owned by the current user: {path}")
        if stat.S_IMODE(metadata.st_mode) != 0o600:
            raise RuntimeError(f"{label} must have mode 0600: {path}")
        with os.fdopen(fd, "r", encoding="utf-8") as source:
            fd = -1
            value = source.read().strip()
    except UnicodeError:
        raise RuntimeError(f"{label} must contain valid UTF-8: {path}") from None
    finally:
        if fd >= 0:
            os.close(fd)
    return value or None


def redact(text: object, value: str | None) -> str:
    """``text`` with every occurrence of ``value`` replaced."""
    result = str(text or "")
    return result.replace(value, "<redacted>") if value else result


def _credential_directory(home: Path, *, uid: int, gid: int, create: bool) -> int | None:
    """An fd for the run user's credential directory, never through a symlink.

    Components created here belong to the run user with mode 0700.
    """
    fd = os.open(home, _DIRECTORY_FLAGS)
    try:
        for part in WORKER_CREDENTIAL_DIR.parts:
            created = False
            if create:
                try:
                    os.mkdir(part, 0o700, dir_fd=fd)
                    created = True
                except FileExistsError:
                    pass
            try:
                child = os.open(part, _DIRECTORY_FLAGS, dir_fd=fd)
            except FileNotFoundError:
                return None
            os.close(fd)
            fd = child
            if created:
                os.fchown(fd, uid, gid)
        result, fd = fd, -1
        return result
    finally:
        if fd >= 0:
            os.close(fd)


def stage(engine: str, environ: Mapping[str, str], *, home: Path, uid: int,
          gid: int) -> str:
    """Move ``engine``'s secret from ``environ`` into its file under ``home``.

    Returns ``staged`` (file written), ``removed`` (no secret, stale file
    deleted), or ``none`` (nothing to do). The file is written to a temporary
    name, owned by ``uid``:``gid`` with mode 0600, then renamed into place.
    A blank or absent secret removes the file, so an unset secret stops working.
    """
    if engine not in ENGINE_SECRETS:
        return "none"
    name, filename = ENGINE_SECRETS[engine]
    value = (environ.get(name) or "").strip()
    directory = _credential_directory(home, uid=uid, gid=gid, create=bool(value))
    if directory is None:
        return "none"
    try:
        if not value:
            try:
                os.unlink(filename, dir_fd=directory)
            except FileNotFoundError:
                return "none"
            return "removed"
        temporary = f".{filename}.tmp"
        try:
            os.unlink(temporary, dir_fd=directory)
        except FileNotFoundError:
            pass
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                     0o600, dir_fd=directory)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            os.fchown(stream.fileno(), uid, gid)
            os.fchmod(stream.fileno(), 0o600)
            stream.write(value + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, filename, src_dir_fd=directory, dst_dir_fd=directory)
        return "staged"
    finally:
        os.close(directory)


def without_secrets(environ: Mapping[str, str]) -> dict[str, str]:
    """``environ`` without any engine secret."""
    return {key: value for key, value in environ.items() if key not in SECRET_NAMES}


def run(argv: Sequence[str], environ: Mapping[str, str], *,
        lookup: Callable[[str], object] = pwd.getpwnam,
        execvpe: Callable[..., object] = os.execvpe,
        log: Callable[[str], object] = lambda line: print(line, file=sys.stderr)) -> int:
    """``-- <command>``: stage this engine's secret, then exec the command
    with every engine secret removed from its environment."""
    if len(argv) < 2 or argv[0] != "--":
        log("engine_credentials: usage: -- <command> [argument ...]")
        return 64
    from .linux_sandbox import WORKER_USER
    engine = environ.get(ENGINE_ENV, "")
    entry = lookup(WORKER_USER)
    result = stage(engine, environ, home=Path(entry.pw_dir), uid=entry.pw_uid,
                   gid=entry.pw_gid)
    if result != "none":
        log(f"engine_credentials: {engine} credential file {result}")
    own = ENGINE_SECRETS.get(engine, ("",))[0]
    for name in SECRET_NAMES:
        if name != own and environ.get(name):
            log(f"engine_credentials: ignored {name}: not a {engine or 'known'} secret")
    command = list(argv[1:])
    execvpe(command[0], command, without_secrets(environ))
    return 0


if __name__ == "__main__":
    raise SystemExit(run(sys.argv[1:], os.environ))
