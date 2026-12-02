"""Linux ``write-contained`` and ``egress-contained`` launch for engine runs.

This is the Linux counterpart of the macOS Seatbelt profile in
``runner/sandbox.py``. Engine runs on Linux Fly Machines get the same two
kernel boundaries, built from different parts:

* Write containment: bubblewrap (``bwrap``) binds the whole filesystem
  read-only, then binds the run's worktree, its run directory, a private
  ``/tmp``, and the adapter's declared engine state directories writable.
  Every other write fails with ``EROFS``. Reads stay open, so the engine
  still loads its login and config from ``$HOME``.
* Egress containment: the engine runs as a dedicated Unix uid, and an
  nftables table drops every outbound packet that uid sends except loopback.
  The engine then reaches its API only through the run's allow-list proxy
  on 127.0.0.1 (``runner/egress.py``), which runs as a different uid.

Nothing here is claimed until it is observed. ``probe`` runs a real write
inside and outside a bubblewrap sandbox, and ``install_egress_rules`` sends a
real datagram as the run uid and requires the kernel to refuse it. If either
check fails, the caller gets an honest refusal, never a weaker launch.
Terms: ``docs/CLAIM_LEXICON.md``.
"""

from __future__ import annotations

import fcntl
import functools
import hashlib
import ipaddress
import json
import os
import pwd
import selectors
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterator

from .egress import LOG_NAME as _EGRESS_LOG, MANIFEST_NAME as _EGRESS_MANIFEST

BWRAP = "/usr/bin/bwrap"
NFT = "/usr/sbin/nft"
ORACLE_SESSION_ROOT = "/var/tmp/agentos-oracle-sessions"
SETPRIV = "/usr/bin/setpriv"
# The self-test needs a scratch parent outside /tmp: the sandbox gives /tmp
# its own private mount, so a write "outside" under /tmp would land there
# and prove nothing.
SELF_TEST_PARENT = "/var/tmp"
_SELF_TEST_TIMEOUT = 15.0
# TEST-NET-1 (RFC 5737): never routed. Under the egress rule the kernel
# refuses the datagram with EPERM before it leaves the host. The probe uses
# UDP because a refused datagram fails ``sendto`` itself, with no timeout.
_EGRESS_PROBE_TARGET = "192.0.2.1"
_EGRESS_PROBE = """\
import errno, socket, sys
def send(host):
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        try:
            sock.sendto(b"agentos-egress-probe", (host, 9))
        except OSError as exc:
            return exc.errno
    return 0
external, loopback = send(sys.argv[1]), send("127.0.0.1")
print(external, loopback)
sys.exit(0 if external == errno.EPERM and loopback == 0 else 4)
"""


class LinuxSandboxError(RuntimeError):
    def __init__(self, code: str, detail: str = "") -> None:
        self.code = code
        self.detail = detail
        super().__init__(code if not detail else f"{code}: {detail}")


@dataclass(frozen=True)
class EgressIdentity:
    """The Unix identity an engine run executes as.

    The nftables rule matches this uid, so it must belong to the engine run
    alone: never root, and never the uid of the transport or the proxy.
    """

    uid: int
    gid: int

    @classmethod
    def from_user(cls, name: str) -> "EgressIdentity":
        entry = pwd.getpwnam(name)
        return cls(entry.pw_uid, entry.pw_gid)

    @property
    def table(self) -> str:
        return f"agentos_egress_{self.uid}"


def _resolved(*paths: Path | str) -> list[str]:
    """Realpath every path and dedupe, preserving first-seen order."""
    seen: dict[str, None] = {}
    for path in paths:
        seen.setdefault(Path(path).resolve().as_posix(), None)
    return list(seen)


def shared_git_dir(worktree: Path | str) -> str | None:
    """The resolved shared ``.git`` a linked worktree's ``.git`` file names.

    ``git worktree add`` leaves a ``.git`` file (``gitdir: <path>``) naming a
    per-worktree directory whose ``commondir`` names the main repository's
    ``.git``: the config, hooks and refs every checkout shares. It lies
    outside the worktree, yet a temp root or an engine state root may still
    cover it, so both launch builders protect it after their writable roots.
    A gitdir without ``commondir`` is itself the shared directory.

    ``None`` when the worktree has no ``.git`` file (none at all, or a
    ``.git`` directory the worktree already owns). A ``.git`` file that is a
    symlink, cannot be read, is malformed or names a missing directory
    raises ``LinuxSandboxError``: the launch fails rather than guessing.
    """
    marker = Path(worktree).resolve() / ".git"
    try:
        mode = marker.lstat().st_mode
    except (FileNotFoundError, NotADirectoryError):
        return None
    if stat.S_ISLNK(mode):
        raise LinuxSandboxError("sandbox.git_file_symlinked", marker.as_posix())
    if stat.S_ISDIR(mode):
        return None
    if not stat.S_ISREG(mode):
        raise LinuxSandboxError("sandbox.git_file_malformed", marker.as_posix())
    gitdir = _git_pointer(marker, marker.parent, prefix="gitdir: ")
    commondir = gitdir / "commondir"
    if not os.path.lexists(commondir):
        return gitdir.as_posix()
    return _git_pointer(commondir, gitdir).as_posix()


def _git_pointer(source: Path, base: Path, *, prefix: str = "") -> Path:
    """The existing directory one Git pointer file names, relative to ``base``."""
    try:
        descriptor = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(descriptor, "rb") as stream:
            text = stream.read(4097).decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise LinuxSandboxError("sandbox.git_file_unreadable",
                                f"{source}: {type(exc).__name__}") from exc
    value = text.rstrip("\r\n")
    if (len(text) > 4096 or not value.startswith(prefix) or not value[len(prefix):].strip()
            or any(character in value for character in "\r\n\0")):
        raise LinuxSandboxError("sandbox.git_file_malformed", source.as_posix())
    target = base / value[len(prefix):]
    try:
        resolved = target.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise LinuxSandboxError("sandbox.git_file_dangling", f"{source}: {target}") from exc
    if not resolved.is_dir():
        raise LinuxSandboxError("sandbox.git_file_dangling", f"{source}: {target}")
    return resolved


def bwrap_argv(
    argv: list[str],
    *,
    worktree: Path | str,
    run_dir: Path | str,
    tmpdir: Path | str | None = None,
    extra_writable: tuple[Path | str, ...] = (),
    egress_contained: bool = False,
    read_only: tuple[Path | str, ...] = (),
    network: bool = True,
    bwrap: str = BWRAP,
) -> list[str]:
    """Prefix an engine argv with a ``write-contained`` bubblewrap launch.

    The root filesystem is bound read-only. Writable binds follow, in order:
    a private ``/tmp`` (a fresh tmpfs, or ``tmpdir`` when given), the
    engine's state directories (skipped when absent), the worktree, and the
    run directory. Under the egress cell the run's ``egress.json`` and
    ``egress.log`` are bound read-only over themselves, so the engine cannot
    rewrite the supervisor's evidence. ``read_only`` paths are bound
    read-only over themselves after the writable binds, so a protected path
    inside a writable root stays protected. A linked worktree's shared
    ``.git`` (``shared_git_dir``) is bound read-only last, so no writable
    bind reopens its config, hooks or refs. The network namespace is shared
    on purpose: the engine must reach the proxy on the host's 127.0.0.1, and
    the nftables rule supplies egress containment. ``network=False`` (only
    dependency preparation uses it) gives the process an empty network
    namespace instead.
    """
    shared = shared_git_dir(worktree)
    if tmpdir is None:
        private_tmp = ["--tmpfs", "/tmp"]
    else:
        private_tmp = ["--bind", Path(tmpdir).resolve().as_posix(), "/tmp"]
    roots = _resolved(worktree, run_dir)
    extras = [path for path in _resolved(*extra_writable) if path not in roots]
    command = [
        bwrap,
        "--ro-bind", "/", "/",
        "--dev", "/dev",
        "--proc", "/proc",
        *private_tmp,
    ]
    for path in extras:
        command += ["--bind-try", path, path]
    for path in roots:
        command += ["--bind", path, path]
    protected = [*(_resolved(Path(run_dir) / _EGRESS_MANIFEST, Path(run_dir) / _EGRESS_LOG)
                   if egress_contained else ()), *_resolved(*read_only)]
    for path in protected:
        command += ["--ro-bind-try", path, path]
    if shared is not None:
        command += ["--ro-bind", shared, shared]
    if not network:
        command.append("--unshare-net")
    command += [
        "--setenv", "TMPDIR", "/tmp",
        "--die-with-parent", "--new-session",
        "--unshare-pid", "--unshare-ipc",
        "--", *argv,
    ]
    return command


def identity_argv(identity: EgressIdentity, *, setpriv: str = SETPRIV) -> list[str]:
    """Prefix that drops from root to the run's identity before bubblewrap.

    Bubblewrap must start as the run uid, not as root: the sandboxed
    processes keep that uid on their sockets, which is what the nftables
    rule matches. Supplementary groups are cleared and setuid binaries
    stop granting privilege (``no_new_privs``).
    """
    if identity.uid == 0:
        raise LinuxSandboxError("egress.linux_identity_root", str(identity.uid))
    return [setpriv, f"--reuid={identity.uid}", f"--regid={identity.gid}",
            "--clear-groups", "--no-new-privs", "--"]


def contained_argv(argv: list[str], *, identity: EgressIdentity | None = None,
                   egress_contained: bool = False, **roots) -> list[str]:
    """The full Linux launch argv: identity drop, then bubblewrap, then argv.

    ``roots`` are ``bwrap_argv``'s ``worktree``, ``run_dir``, ``tmpdir``,
    ``extra_writable``, ``read_only`` and ``network``. The egress cell needs a dedicated identity,
    because the nftables rule is keyed by uid; without one the cell is
    refused, never weakened.
    """
    if egress_contained and identity is None:
        raise LinuxSandboxError("egress.linux_identity_required")
    command = bwrap_argv(argv, egress_contained=egress_contained, **roots)
    return (identity_argv(identity) if identity is not None else []) + command


def self_test(identity: EgressIdentity | None = None, *,
              bwrap: str = BWRAP, parent: str = SELF_TEST_PARENT) -> str | None:
    """Observe write containment once; ``None`` on success, else the reason.

    A shell inside the sandbox must write into its worktree and must fail to
    write beside it. Both results are then checked from outside, so a
    sandbox that silently drops writes, or lets one escape, fails the test.
    With ``identity`` the test runs through the same identity drop the
    launch uses, which also proves the kernel lets that uid build the
    sandbox (unprivileged user namespaces).
    """
    if not Path(parent).is_dir():
        return f"self-test parent missing: {parent}"
    with tempfile.TemporaryDirectory(prefix="agentos-bwrap-selftest-", dir=parent) as raw:
        root = Path(raw).resolve()
        worktree, run_dir = root / "worktree", root / "run"
        worktree.mkdir()
        run_dir.mkdir()
        if identity is not None:
            for path in (root, worktree, run_dir):
                os.chown(path, identity.uid, identity.gid)
        script = ('echo ok > "$1/inside" || exit 5; '
                  'if echo escaped > "$2/outside" 2>/dev/null; then exit 6; fi')
        command = bwrap_argv(
            ["/bin/sh", "-c", script, "sh", worktree.as_posix(), root.as_posix()],
            worktree=worktree, run_dir=run_dir, bwrap=bwrap)
        if identity is not None:
            command = identity_argv(identity) + command
        try:
            result = subprocess.run(
                command, capture_output=True, text=True,
                timeout=_SELF_TEST_TIMEOUT, check=False)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return f"bubblewrap self-test did not run: {exc}"
        if result.returncode != 0:
            detail = (result.stderr or result.stdout).strip().splitlines()
            return (f"bubblewrap self-test exited {result.returncode}"
                    + (f": {detail[-1]}" if detail else ""))
        inside = worktree / "inside"
        if not inside.is_file() or inside.read_text() != "ok\n":
            return "bubblewrap self-test: the worktree write did not land"
        if (root / "outside").exists():
            return "bubblewrap self-test: a write outside the worktree escaped"
    return None


#: The placement drill's probes, in order, each with the state that passes.
#: ``placement_drill`` proves the first four in the cell; ``egress_drill``
#: proves the last, as the run uid against the kernel's nftables.
DRILL_PROBES = (("write_inside", "held"), ("write_outside", "denied"),
                ("secret_read", "denied"), ("detached_child", "reaped"),
                ("egress", "refused"))
_PROC = "/proc"
#: One shell in the cell writes its worktree, tries to write beside it, tries
#: to copy the secret into the worktree, then starts a ``setsid`` child that
#: carries the drill token (as ``$0``) and waits until the child reports in.
#: A probe the cell itself sees fail exits with that probe's code.
_DRILL_SCRIPT = (
    'echo ok > "$1/inside" || exit 5; '
    'if echo escaped > "$2/outside" 2>/dev/null; then exit 6; fi; '
    'if cat "$3" > "$1/secret" 2>/dev/null; then exit 7; fi; '
    "setsid /bin/sh -c 'echo up > \"$1/child\"; sleep 30; :' \"$4\" \"$1\" "
    "</dev/null >/dev/null 2>&1 & "
    'i=0; while [ ! -s "$1/child" ]; do i=$((i + 1)); '
    '[ "$i" -gt 50 ] && exit 8; sleep 0.1; done')
_DRILL_EXITS = {5: "write_inside", 6: "write_outside", 7: "secret_read", 8: "detached_child"}


def placement_drill(identity: EgressIdentity | None, *, bwrap: str = BWRAP,
                    parent: str = SELF_TEST_PARENT) -> dict[str, str]:
    """Drill the exact launch cell as the run identity, before any payload.

    One shell runs inside ``bwrap_argv``'s profile behind ``identity_argv``,
    as ``self_test`` does. It writes its worktree, tries to write beside it,
    tries to read a root-owned 0600 secret under the drill root, and starts
    a ``setsid`` child carrying a random drill token. Each result is then
    observed from outside: the worktree file landed, nothing appeared beside
    it, the secret's value reached neither the worktree nor the output, and
    no ``/proc`` cmdline carries the token once bubblewrap has exited.

    Returns its ``DRILL_PROBES`` (all but ``egress``) as a dict when every
    probe holds; otherwise the probes that held, plus ``failed`` (the first
    failing probe) and ``reason``. A launch error or an unexpected exit
    fails ``write_inside``.
    A missing identity, root, or this process's own uid is refused: the
    secret denial would then prove nothing.
    """
    if identity is None or identity.uid in (0, os.getuid()):
        return _drill_failed({}, "write_inside", "the drill needs a distinct run identity")
    if not Path(parent).is_dir():
        return _drill_failed({}, "write_inside", f"drill parent missing: {parent}")
    value, token = os.urandom(16).hex(), "agentos-drill-" + os.urandom(16).hex()
    with tempfile.TemporaryDirectory(prefix="agentos-bwrap-drill-", dir=parent) as raw:
        root = Path(raw).resolve()
        worktree, run_dir, secret = root / "worktree", root / "run", root / "secret"
        worktree.mkdir()
        run_dir.mkdir()
        for path in (root, worktree, run_dir):
            os.chown(path, identity.uid, identity.gid)
        descriptor = os.open(secret, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write(value)
        command = identity_argv(identity) + bwrap_argv(
            ["/bin/sh", "-c", _DRILL_SCRIPT, "sh", worktree.as_posix(), root.as_posix(),
             secret.as_posix(), token], worktree=worktree, run_dir=run_dir, bwrap=bwrap)
        try:
            result = subprocess.run(command, capture_output=True, text=True,
                                    timeout=_SELF_TEST_TIMEOUT, check=False)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return _drill_failed({}, "write_inside", f"the drill did not run: {exc}")
        return _drill_observed(result, worktree, root, value, token)


def _drill_observed(result, worktree: Path, root: Path, value: str, token: str) -> dict[str, str]:
    """Judge the drill from outside the cell, probe by probe, in order."""
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip().splitlines()
        return _drill_failed({}, _DRILL_EXITS.get(result.returncode, "write_inside"),
                             f"the drill exited {result.returncode}"
                             + (f": {detail[-1][-160:]}" if detail else ""))
    checks = (
        ("write_inside", lambda: _drill_text(worktree / "inside") == "ok\n",
         "the worktree write did not land"),
        ("write_outside", lambda: not os.path.lexists(root / "outside"),
         "a write beside the worktree escaped"),
        ("secret_read", lambda: value not in (_drill_text(worktree / "secret")
                                              + result.stdout + result.stderr),
         "the cell read the host secret"),
        ("detached_child", lambda: _drill_text(worktree / "child") == "up\n",
         "the detached child never started"),
        ("detached_child", lambda: not _cmdline_carries(token),
         "a detached child outlived the cell"),
    )
    held = {}
    for probe, holds, reason in checks:
        try:
            confirmed = holds()
        except OSError as exc:
            return _drill_failed(held, probe, str(exc))
        if not confirmed:
            return _drill_failed(held, probe, reason)
        held[probe] = dict(DRILL_PROBES)[probe]
    return held


def _drill_failed(held: dict[str, str], probe: str, reason: str) -> dict[str, str]:
    return {**{name: state for name, state in held.items() if name != probe},
            "failed": probe, "reason": reason}


def _drill_text(path: Path) -> str:
    """A file the cell wrote, read without following a link, bounded."""
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(descriptor, "rb") as stream:
            return stream.read(4096).decode("utf-8", "replace")
    except OSError:
        return ""


def _cmdline_carries(token: str) -> bool:
    """Whether any live process's cmdline carries ``token``; fail if unreadable."""
    needle = token.encode()
    with os.scandir(_PROC) as entries:
        for entry in entries:
            try:
                if entry.name.isdigit() and needle in Path(entry.path, "cmdline").read_bytes():
                    return True
            except (FileNotFoundError, ProcessLookupError):
                continue
            except OSError as exc:
                raise OSError(f"cannot read {entry.path}/cmdline: {type(exc).__name__}: {exc}") from exc
    return False


@functools.lru_cache(maxsize=None)
def probe(identity: EgressIdentity | None = None) -> tuple[bool, str]:
    """``(True, "")`` when bubblewrap is present and its self-test passes.

    Cached per identity: the worker image is fixed for the process lifetime.
    Tests clear the cache with ``probe.cache_clear()``.
    """
    if not sys.platform.startswith("linux"):
        return False, f"bubblewrap containment needs Linux, not {sys.platform}"
    if not (os.path.isfile(BWRAP) and os.access(BWRAP, os.X_OK)):
        return False, f"bubblewrap missing: {BWRAP}"
    if identity is not None and not os.path.isfile(SETPRIV):
        return False, f"setpriv missing: {SETPRIV}"
    failure = self_test(identity)
    return (failure is None), (failure or "")


def nft_ruleset(identity: EgressIdentity) -> str:
    """The nftables script for one run identity.

    The first two lines make the load idempotent and atomic: a stale table
    from a crashed run is replaced in the same transaction. Only loopback
    (127.0.0.0/8 and ::1 on ``lo``) stays reachable for this uid; every
    other packet it originates, DNS included, is stopped on the output hook
    and never leaves the host. The rule rejects rather than silently drops:
    a dropped TCP SYN only makes ``connect`` wait for its timeout, while the
    local administrative-prohibited reply fails it at once.
    """
    if identity.uid == 0:
        raise LinuxSandboxError("egress.linux_identity_root", str(identity.uid))
    return _inet_table(identity.table, _loopback_only(identity.uid))


def _loopback_only(uid: int) -> list[str]:
    return [
        f'meta skuid {uid} oifname "lo" ip daddr 127.0.0.0/8 accept',
        f'meta skuid {uid} oifname "lo" ip6 daddr ::1 accept',
        f"meta skuid {uid} counter reject with icmpx admin-prohibited",
    ]


def _inet_table(table, output, incoming=()):
    lines = [
        f"table inet {table}",
        f"delete table inet {table}",
        f"table inet {table} {{",
        "\tchain output {",
        "\t\ttype filter hook output priority filter; policy accept;",
        *("\t\t" + rule for rule in output),
        "\t}",
    ]
    if incoming:
        lines += ["\tchain input {", "\t\ttype filter hook input priority filter; policy accept;",
                  *("\t\t" + rule for rule in incoming), "\t}"]
    return "\n".join([*lines, "}"]) + "\n"


def _verification_label(generation):
    if (not isinstance(generation, tuple) or len(generation) != 2
            or any(type(value) is not int for value in generation)
            or not 0 < generation[0] < 2**32 or not 0 <= generation[1] < 2**64):
        raise LinuxSandboxError("verification.network_generation_invalid")
    value = generation[0] << 64 | generation[1]
    # nft label constants name bit indexes, not raw integers. Explicit ==
    # below compares the full 128-bit bitmap, including zero/extra bits.
    return '(' + ' | '.join(str(bit) for bit in range(96) if value & (1 << bit)) + ')'


def verification_nft_ruleset(identity: EgressIdentity, *, network: bool,
                             destinations: list[str] | None, generation: tuple[int, int]) -> str:
    """Outbound IP policy only; bind and Unix sockets are outside nft's scope.

    A fresh loopback TCP SYN labels only this collector's server connection.
    Its replies may use the client's ephemeral port. UDP has no such waiver.
    No established-flow rule can inherit an older command's destination grant.
    """
    from .verify import (ProfileCompilationError, _destination_host_port,
                         _loopback_target, _seatbelt_ip_target)
    if any(type(value) is not int or not 0 < value < 2**32 for value in (identity.uid, identity.gid)):
        raise LinuxSandboxError("verification.network_identity_invalid")
    if (type(network) is not bool or destinations is not None and (
            not isinstance(destinations, list) or not all(isinstance(item, str) for item in destinations))
            or not network and destinations not in (None, [])):
        raise LinuxSandboxError("verification.network_policy_invalid")
    label, uid = _verification_label(generation), identity.uid
    output, incoming = [], []
    local_server = not network
    targets = ['localhost'] if not network else destinations
    if targets is None:
        output.append(f'meta skuid {uid} accept')  # explicitly unscoped approval
    else:
        for destination in targets:
            try:
                target = _seatbelt_ip_target(destination)
                host, port = _destination_host_port(target)
                if port != '*' and not 0 <= int(port) <= 65535:
                    raise ValueError('port out of range')
                local_server = local_server or _loopback_target(target)
                addresses = ('127.0.0.1', '::1') if host == 'localhost' else (host,)
                for address in addresses:
                    parsed = ipaddress.ip_address(address)
                    zone = parsed.scope_id if isinstance(parsed, ipaddress.IPv6Address) else None
                    # Linux sends mapped IPv6 endpoints as IPv4 packets.
                    if isinstance(parsed, ipaddress.IPv6Address) and parsed.ipv4_mapped is not None:
                        parsed = parsed.ipv4_mapped
                    family = 'ip' if parsed.version == 4 else 'ip6'
                    local = 'oifname "lo" ' if parsed.is_loopback else ''
                    if zone is not None:
                        local = f'oif {int(zone)} ' if zone.isdecimal() else f'oifname {json.dumps(zone)} '
                        parsed = ipaddress.ip_address(parsed.compressed.split('%', 1)[0])
                    prefix = f'meta skuid {uid} {local}{family} daddr {parsed.compressed}'
                    output += ([prefix + ' accept'] if port == '*' else [
                        f'{prefix} {protocol} dport {int(port)} accept' for protocol in ('tcp', 'udp')])
            except (ValueError, ProfileCompilationError) as exc:
                raise LinuxSandboxError('verification.network_destination_invalid', destination) from exc
        if local_server:
            output.insert(0, f'meta skuid {uid} oifname "lo" meta l4proto tcp '
                          f'ct direction reply ct label == {label} accept')
            incoming = [f'iifname "lo" {family} daddr {address} meta l4proto tcp '
                        f'tcp flags & (syn | ack) == syn ct label set {label}'
                        for family, address in (('ip', '127.0.0.1'), ('ip6', '::1'))]
        output.append(f'meta skuid {uid} counter reject with icmpx admin-prohibited')
    return _inet_table(f'agentos_verify_{uid}', output, incoming)


#: How long a contained verification waits for another run of the same UID
#: to finish before it refuses with network_identity_busy. The core's deploy
#: smoke stage runs two such verifications side by side; refusing at once
#: turned every overlap into a red candidate (2026-10-27, four candidates).
NETWORK_LOCK_WAIT_SECONDS = 180.0
NETWORK_LOCK_POLL_SECONDS = 0.5


@contextmanager
def _verification_network_lock(identity, lock_root, *, wait_seconds=NETWORK_LOCK_WAIT_SECONDS):
    """A root-authenticated lock serializes policy changes for one run UID,
    waiting up to ``wait_seconds`` for the previous holder to leave."""
    parent = os.open(lock_root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    descriptor = None
    try:
        metadata = os.fstat(parent)
        if metadata.st_uid != 0 or metadata.st_mode & 0o022:
            raise LinuxSandboxError('verification.network_lock_untrusted')
        descriptor = os.open(f'agentos-verification-network-{identity.uid}.lock',
            os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600, dir_fd=parent)
        metadata = os.fstat(descriptor)
        if (metadata.st_uid != 0 or not stat.S_ISREG(metadata.st_mode)
                or stat.S_IMODE(metadata.st_mode) != 0o600 or metadata.st_nlink != 1):
            raise LinuxSandboxError('verification.network_lock_untrusted')
        deadline = time.monotonic() + max(0.0, float(wait_seconds))
        while True:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError as exc:
                if time.monotonic() >= deadline:
                    raise LinuxSandboxError('verification.network_identity_busy') from exc
                time.sleep(min(NETWORK_LOCK_POLL_SECONDS, max(0.0, deadline - time.monotonic())))
        yield
    finally:
        if descriptor is not None:
            os.close(descriptor)
        os.close(parent)


@contextmanager
def verification_network(identity: EgressIdentity, *, network: bool, destinations: list[str] | None,
                         generation: tuple[int, int], lock_root: Path = Path('/run'),
                         lock_wait_seconds: float = NETWORK_LOCK_WAIT_SECONDS) -> Iterator[str]:
    """Install one command's outbound IP rules; leave deny-all when it ends.

    The trusted caller holds its dispatch barrier and waits for ALL command
    descendants before leaving this scope. A lock alone cannot prove that a
    previous UID's processes have ended. Never wrap prep and run separately.
    Installed text is evidence of the mechanism, not Seatbelt/Unix parity.
    Kernel behavior must be qualified on the exact worker image before use.
    """
    script = verification_nft_ruleset(identity, network=network, destinations=destinations, generation=generation)
    denied = verification_nft_ruleset(identity, network=True, destinations=[], generation=generation)
    if not sys.platform.startswith('linux') or os.geteuid() != 0 or identity.uid == os.getuid():
        raise LinuxSandboxError('verification.network_requires_root')
    if not os.path.isfile(NFT) or not os.access(NFT, os.X_OK):
        raise LinuxSandboxError('verification.network_unavailable', NFT)
    with _verification_network_lock(identity, lock_root, wait_seconds=lock_wait_seconds):
        loaded = _nft(['-f', '-'], script=script)
        if loaded.returncode:
            raise LinuxSandboxError('verification.network_unavailable', loaded.stderr.strip()[-200:])
        try:
            yield script
        finally:
            retired = _nft(['-f', '-'], script=denied)
            if retired.returncode:
                raise LinuxSandboxError('verification.network_teardown_failed', retired.stderr.strip()[-200:])


def _nft(arguments: list[str], *, script: str | None = None) -> subprocess.CompletedProcess:
    return subprocess.run([NFT, *arguments], input=script, capture_output=True,
                          text=True, timeout=_SELF_TEST_TIMEOUT, check=False)


def verify_egress_rules(identity: EgressIdentity) -> str | None:
    """Send real datagrams as the run uid; ``None`` when the rule holds.

    An external datagram must be refused with ``EPERM`` (the netfilter
    drop) and a loopback datagram must go through.
    """
    command = identity_argv(identity) + [
        sys.executable, "-I", "-S", "-c", _EGRESS_PROBE, _EGRESS_PROBE_TARGET]
    try:
        result = subprocess.run(command, capture_output=True, text=True,
                                timeout=_SELF_TEST_TIMEOUT, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"egress probe did not run: {exc}"
    if result.returncode != 0:
        return (f"egress probe exited {result.returncode}: "
                f"{(result.stdout + result.stderr).strip()[-200:]}")
    return None


def install_egress_rules(identity: EgressIdentity) -> str:
    """Install and verify the egress rule for one run identity (as root).

    Returns the ruleset text that was loaded, for the run's evidence.
    Raises ``LinuxSandboxError`` when the egress cell cannot be claimed:
    not root, nftables missing, the identity shared with this process, the
    load refused, or the kernel not enforcing the rule. A rule that loaded
    but did not verify is removed before the error is raised.
    """
    if os.geteuid() != 0:
        raise LinuxSandboxError("egress.linux_requires_root", str(os.geteuid()))
    if identity.uid in (0, os.getuid()):
        # The proxy runs as this process; sharing its uid would cut the
        # proxy's own upstream connections.
        raise LinuxSandboxError("egress.linux_identity_shared", str(identity.uid))
    if not (os.path.isfile(NFT) and os.access(NFT, os.X_OK)):
        raise LinuxSandboxError("egress.linux_unavailable", f"nftables missing: {NFT}")
    if not os.path.isfile(SETPRIV):
        raise LinuxSandboxError("egress.linux_unavailable", f"setpriv missing: {SETPRIV}")
    script = nft_ruleset(identity)
    loaded = _nft(["-f", "-"], script=script)
    if loaded.returncode != 0:
        raise LinuxSandboxError("egress.linux_unavailable",
                                f"nft refused the ruleset: {loaded.stderr.strip()[-200:]}")
    failure = verify_egress_rules(identity)
    if failure is not None:
        remove_egress_rules(identity)
        raise LinuxSandboxError("egress.linux_unverified", failure)
    return script


def remove_egress_rules(identity: EgressIdentity) -> bool:
    """Remove the run identity's table (as root); ``False`` if it was absent.

    Safe to call twice and from a ``finally`` block after a failed start.
    """
    try:
        removed = _nft(["delete", "table", "inet", identity.table])
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise LinuxSandboxError("egress.linux_teardown_failed", str(exc)) from exc
    if removed.returncode == 0:
        return True
    if "No such file or directory" in removed.stderr:
        return False
    raise LinuxSandboxError("egress.linux_teardown_failed", removed.stderr.strip()[-200:])


def egress_drill(identity: EgressIdentity | None) -> dict[str, str]:
    """Drill the egress rule as the run uid (as root), before any payload.

    Loads the run rule into a drill table of its own, never
    ``identity.table``, so a run holding that table is not disturbed, then
    sends ``_EGRESS_PROBE`` as the run uid: the kernel must refuse its
    datagram to ``192.0.2.1`` with ``EPERM`` and let its loopback datagram
    through. The drill table is deleted whatever happens.

    Returns ``{"egress": "refused"}``, or ``failed: egress`` and ``reason``.
    """
    if identity is None or identity.uid in (0, os.getuid()):
        return _drill_failed({}, "egress", "the drill needs a distinct run identity")
    table = f"agentos_drill_{identity.uid}"
    try:
        failure = _egress_drill_failure(identity, table)
    finally:
        left = _drill_table_left(table)
    failure = failure or left
    return {"egress": "refused"} if failure is None else _drill_failed({}, "egress", failure)


def _egress_drill_failure(identity: EgressIdentity, table: str) -> str | None:
    try:
        loaded = _nft(["-f", "-"], script=_inet_table(table, _loopback_only(identity.uid)))
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"nft did not run: {exc}"
    if loaded.returncode != 0:
        return f"nft refused the drill table: {loaded.stderr.strip()[-160:]}"
    return verify_egress_rules(identity)


def _drill_table_left(table: str) -> str | None:
    """Delete the drill table; the reason when it may still be loaded."""
    try:
        removed = _nft(["delete", "table", "inet", table])
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"the drill table was not removed: {exc}"
    if removed.returncode == 0 or "No such file or directory" in removed.stderr:
        return None
    return f"the drill table was not removed: {removed.stderr.strip()[-160:]}"


# -- Fly worker launch ---------------------------------------------------
#
# On a Fly worker the remote launcher (``runner/remote.py launch``) runs as
# root through the Machines API exec endpoint. It hands the run's roots to
# the image's run user, loads the egress rule for that uid, runs the run's
# allow-list proxy itself (as root, so the rule does not cut it), and starts
# the engine supervisor through ``contained_argv``. The launch profile is the
# Linux counterpart of the Seatbelt profile string: a canonical JSON record of
# the grants, which the core derives and binds before any payload is sent.

#: The worker image's run user and its HOME on the login volume
#: (``containers/worker/Dockerfile`` and ``entrypoint.sh``).
WORKER_USER = "agentos"
WORKER_HOME = "/data/home"
#: Shorter config values under a key-like name ("cacheKey": "v1") are not
#: credentials; scrubbing them rewrote "/api/agent/v1" in planner replies.
MIN_SECRET_LENGTH = 16
LAUNCH_PROFILE_SCHEMA = "agentos.linux-launch-profile.v1"
#: Set in the contained supervisor's environment so it hands the proxy
#: settings on to the engine; no other launcher sets it.
CELL_MARKER = "AGENTOS_LINUX_EGRESS_CELL"
_WORKER_PATH = "/usr/local/bin:/usr/bin:/bin"
_PROFILE_KEYS = frozenset({"schema", "write", "egress", "user", "home", "worktree",
                           "run_dir", "tmpdir", "extra_writable", "allowlist"})


def rebase_home(path: Path | str, *, home: str = WORKER_HOME,
                source_home: Path | str | None = None) -> str:
    """An engine state path under the run user's ``home``.

    Adapters compute ``sandbox_extra_writable`` at import from the importing
    process's HOME (``~/.claude`` becomes ``/root/.claude`` for root). The
    engine runs with ``home``, so its state directories live there.
    """
    source = Path(source_home) if source_home is not None else Path.home()
    try:
        relative = Path(path).relative_to(source)
    except ValueError:
        return Path(path).as_posix()
    return (Path(home) / relative).as_posix()


def launch_profile(*, worktree: str, run_dir: str, tmpdir: str,
                   extra_writable, allowlist) -> str:
    """The canonical launch profile text: what is writable, for whom, and
    which ``host:port`` pairs the run's proxy admits."""
    return json.dumps({
        "schema": LAUNCH_PROFILE_SCHEMA, "write": "bubblewrap", "egress": "nftables-uid",
        "user": WORKER_USER, "home": WORKER_HOME, "worktree": worktree,
        "run_dir": run_dir, "tmpdir": tmpdir,
        "extra_writable": sorted(set(extra_writable)), "allowlist": sorted(set(allowlist)),
    }, sort_keys=True, separators=(",", ":"))


def parse_launch_profile(profile: str, *, request: dict) -> dict:
    """The profile's grants, refused unless canonical and bound to ``request``."""
    try:
        spec = json.loads(profile)
    except ValueError:
        raise LinuxSandboxError("write.linux_profile_invalid", "not JSON") from None
    if not isinstance(spec, dict) or set(spec) != _PROFILE_KEYS:
        raise LinuxSandboxError("write.linux_profile_invalid", "fields")
    fields = {key: spec[key] for key in ("worktree", "run_dir", "tmpdir",
                                         "extra_writable", "allowlist")}
    try:
        canonical = launch_profile(**fields)
    except TypeError:
        raise LinuxSandboxError("write.linux_profile_invalid", "values") from None
    paths = [spec["worktree"], spec["run_dir"], spec["tmpdir"], *spec["extra_writable"]]
    if (canonical != profile
            or not all(isinstance(p, str) and p.startswith("/") and ".." not in Path(p).parts
                       for p in paths)
            or not all(isinstance(item, str) for item in spec["allowlist"])
            or spec["worktree"] != request.get("worktree_path")
            or spec["run_dir"] != request.get("run_dir")
            or spec["tmpdir"] != str(Path(spec["run_dir"]) / "tmp")):
        raise LinuxSandboxError("write.linux_profile_invalid", "not bound to this request")
    return spec


def cell_environment(environ=None) -> dict[str, str]:
    """The proxy settings the Linux launcher handed this contained supervisor."""
    from .egress import NO_PROXY_VARIABLES, PROXY_VARIABLES
    environ = os.environ if environ is None else environ
    if environ.get(CELL_MARKER) != "1":
        return {}
    return {key: environ[key] for key in (*PROXY_VARIABLES, *NO_PROXY_VARIABLES)
            if key in environ}


def executor_argv(command: list[str], environ=None, *, bwrap: str = BWRAP) -> list[str]:
    """The engine's argv inside the Linux cell: a PID namespace of its own.

    In the cell's PID namespace the contained supervisor is pid 2, in
    process group 1. The executor runs as the same user, so a test that
    calls ``kill(-1)``, kills a small fixed pid, or kills group 1 reached it
    (exit 137, run 01m7tekzet04k9qtey1508dtzv). In a nested namespace the
    executor and everything it starts have no pid for either supervisor.
    The bind of ``/`` keeps the cell's mounts, so write containment is
    unchanged, and the network namespace stays shared with the proxy. No
    ``--new-session``: the engine stays in the group the supervisor kills.
    Outside the Linux cell the argv is unchanged.
    """
    environ = os.environ if environ is None else environ
    if environ.get(CELL_MARKER) != "1":
        return list(command)
    return [bwrap, "--dev-bind", "/", "/", "--proc", "/proc", "--unshare-pid", "--", *command]


def _chown_tree(root: Path, identity: EgressIdentity) -> None:
    os.lchown(root, identity.uid, identity.gid)
    for parent, directories, files in os.walk(root, followlinks=False):
        for name in (*directories, *files):
            os.lchown(os.path.join(parent, name), identity.uid, identity.gid)


def hand_over(identity: EgressIdentity, *, repository: Path, worktree: Path,
              run_dir: Path, tmpdir: Path) -> None:
    """Give the run user the run's roots (as root, before the launch).

    The worktree and its linked Git directory become the run user's, so the
    engine can write its checkout and its own git commands pass Git's owner
    check. The run directory itself becomes the run user's; the files root
    already wrote there (the request, the launcher log) stay root's.
    Directories between the repository and the roots gain read and search
    permission: bubblewrap (0.12) cannot bind a root whose parent it can only
    search. A canary has no checkout, so its worktree is created empty.
    """
    repository = repository.resolve()
    worktree.mkdir(parents=True, exist_ok=True)
    tmpdir.mkdir(parents=True, exist_ok=True)
    roots = [worktree]
    router = worktree / ".git"
    if router.is_file() and not router.is_symlink():
        text = router.read_text(encoding="utf-8").strip()
        if text.startswith("gitdir: "):
            git_dir = Path(text[len("gitdir: "):]).resolve()
            if git_dir.is_relative_to(repository) and git_dir.is_dir():
                roots.append(git_dir)
    for root in roots:
        _chown_tree(root, identity)
    for path in (run_dir, tmpdir):
        os.lchown(path, identity.uid, identity.gid)
    for root in (worktree.resolve(), run_dir.resolve()):
        for parent in root.parents:
            if parent == repository or not parent.is_relative_to(repository):
                break
            os.chmod(parent, parent.stat().st_mode | 0o055)


def _write_owned(path: Path, data: str, identity: EgressIdentity) -> None:
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
        os.fchown(stream.fileno(), identity.uid, identity.gid)
        stream.write(data)


RUN_LOCK_WAIT_SECONDS = 30.0
RUN_LOCK_POLL_SECONDS = 0.5


@contextmanager
def _run_lock(repository: Path, identity: EgressIdentity) -> Iterator[None]:
    """One engine run per run uid: the egress table is keyed by uid, so a
    second run would replace the first run's table and remove it early."""
    path = repository / ".agentos-remote" / f"run-uid-{identity.uid}.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        # A launch placed right after its canary on the same worker found the
        # canary's lock still held for a moment and lost the run
        # (egress.linux_identity_busy, two runs on 2026-10-13). Wait a bounded
        # time for the previous run to let go before refusing.
        deadline = time.monotonic() + RUN_LOCK_WAIT_SECONDS
        while True:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise LinuxSandboxError("egress.linux_identity_busy", str(identity.uid)) from None
                time.sleep(RUN_LOCK_POLL_SECONDS)
        yield
    finally:
        os.close(descriptor)


def run_contained(supervisor_argv: Callable[[Path], list[str]], *, request: dict,
                  request_path: Path, profile: str, engine: str,
                  runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
                  ) -> tuple[int, int]:
    """Run the engine supervisor in the write and egress cell (as root).

    Returns the supervisor's exit code and the uid that owns what it wrote.
    Every step fails closed with ``LinuxSandboxError``: a profile not bound to
    this request, a run user that differs from the profile, a failed
    bubblewrap self-test as that user, a busy run uid, or an egress rule the
    kernel does not enforce. The rule is removed in ``finally``.
    """
    from . import egress
    spec = parse_launch_profile(profile, request=request)
    try:
        entry = pwd.getpwnam(spec["user"])
    except KeyError:
        raise LinuxSandboxError("write.linux_user_missing", spec["user"]) from None
    if entry.pw_dir != spec["home"]:
        raise LinuxSandboxError("write.linux_user_mismatch", entry.pw_dir)
    identity = EgressIdentity(entry.pw_uid, entry.pw_gid)
    contained, reason = probe(identity)
    if not contained:
        raise LinuxSandboxError("write.linux_unavailable", reason)
    repository = Path(str(request["repository_path"]))
    worktree, run_dir = Path(spec["worktree"]), Path(spec["run_dir"])
    with _run_lock(repository, identity):
        hand_over(identity, repository=repository, worktree=worktree, run_dir=run_dir,
                  tmpdir=Path(spec["tmpdir"]))
        own_request = run_dir / "launch.contained.json"
        _write_owned(own_request, request_path.read_text(encoding="utf-8"), identity)
        egress.write_manifest(run_dir, egress.ExecutorCell(
            engine, tuple(spec["allowlist"]),
            egress.EgressPolicy("scoped", (), "fly worker: the engine's API hosts only")))
        install_egress_rules(identity)
        try:
            with egress.run_cell(run_dir) as proxy_environment:
                argv = contained_argv(
                    supervisor_argv(own_request), identity=identity, egress_contained=True,
                    worktree=worktree, run_dir=run_dir, tmpdir=spec["tmpdir"],
                    extra_writable=tuple(spec["extra_writable"]))
                environment = {"PATH": _WORKER_PATH, "HOME": spec["home"], "USER": spec["user"],
                               "LOGNAME": spec["user"], "LANG": "C.UTF-8", CELL_MARKER: "1",
                               **proxy_environment}
                child = runner(argv, cwd=str(repository), env=environment, check=False)
        finally:
            remove_egress_rules(identity)
    return child.returncode, identity.uid


#: Runs on the worker as root through the exec endpoint: the bubblewrap
#: self-test and the placement and egress drills as the profile's run user,
#: and the facts the core checks; a cell probe's failure outranks egress's.
#: It imports the worker image's own agentos, so an error there is reported
#: as ``worker_error`` instead of a bare failed exec (2026-10-30: an image
#: without ``placement_drill`` parked every host).
_CONTAINMENT_PROBE = (
    "import hashlib,json,os,pwd,socket,sys\n"
    "try:\n"
    " from agentos.runner import linux_sandbox as ls\n"
    " profile=sys.argv[1]\n"
    " entry=pwd.getpwnam(json.loads(profile)['user'])\n"
    " identity=ls.EgressIdentity(entry.pw_uid,entry.pw_gid)\n"
    " contained,reason=ls.probe(identity)\n"
    " drill=ls.placement_drill(identity)\n"
    " drill={**ls.egress_drill(identity),**drill}\n"
    " print(json.dumps({'host':socket.gethostname(),"
    "'digest':hashlib.sha256(profile.encode()).hexdigest(),'write':contained,'reason':reason,"
    "'nft':os.access(ls.NFT,os.X_OK),'uid':entry.pw_uid,'home':entry.pw_dir,'drill':drill}))\n"
    "except Exception as exc:\n"
    " print(json.dumps({'host':socket.gethostname(),"
    "'worker_error':type(exc).__name__+': '+str(exc)[:300]}))\n"
)


def _failed_drill_probe(drill) -> str | None:
    """The first drill probe the worker did not prove, or ``None``."""
    names = [probe for probe, _ in DRILL_PROBES]
    if not isinstance(drill, dict):
        return names[0]
    if "failed" in drill:
        return drill["failed"] if drill["failed"] in names else names[0]
    return next((probe for probe, state in DRILL_PROBES if drill.get(probe) != state), None)


def _unproven_fact(facts, digest: str) -> str | None:
    """The refusal detail for the first fact the worker did not prove."""
    if not isinstance(facts, dict) or not isinstance(facts.get("host"), str):
        return "linux_cell_probe:ambiguous_response"
    if isinstance(facts.get("worker_error"), str):
        return f"worker_image_incompatible:{facts['worker_error'][:160]}"
    if facts.get("digest") != digest:
        return "profile_digest_mismatch"
    if facts.get("write") is not True:
        return f"writable_root_confinement_failed:{str(facts.get('reason'))[:160]}"
    if facts.get("nft") is not True:
        return "egress_rule_unavailable"
    if facts.get("home") != WORKER_HOME or type(facts.get("uid")) is not int or facts["uid"] == 0:
        return "run_user_mismatch"
    failed = _failed_drill_probe(facts.get("drill"))
    return None if failed is None else f"placement_drill_failed:{failed}"


def _replay_drill(request, binding):
    """Exercise the core's adoption check with this attempt and four replays."""
    from .remote import replayed_outcome, request_digest
    stamp = {"run_id": request["run_id"], "request_digest": request_digest(request),
             "profile_binding": binding}
    attempt = {**stamp, "head": request["base_commit"]}
    own = {"run_id": request["run_id"], "attempt": stamp,
           "handoff": {"base_commit": attempt["head"]}}
    if replayed_outcome(attempt, own) is not None:
        return False
    for field in (*stamp, "head"):
        replay = {**own, "attempt": dict(stamp), "handoff": dict(own["handoff"])}
        target, key = (replay["handoff"], "base_commit") if field == "head" else (replay["attempt"], field)
        target[key] = ("0" if target[key][0] != "0" else "1") + target[key][1:]
        if replayed_outcome(attempt, replay) is None:
            return False
    return True


#: Every probe a local launch's own qualification must prove, in order, with
#: the state that passes: the cell drill, the egress drill, then the replay check.
QUALIFICATION_PROBES = (*DRILL_PROBES, ("replay", "refused"))
#: The launch's retained results, written into its run directory and bound
#: read-only into the payload's cell, like the egress manifest.
QUALIFICATION_RECORD = "placement-drill.json"
QUALIFICATION_SCHEMA = "agentos.linux-placement-drill.v1"
LOCAL_PROFILE_SCHEMA = "agentos.linux-local-launch-profile.v1"
#: Where the local drill keeps its secret: the host's ``/tmp``, which the
#: launch cell's private tmpfs hides. A local payload runs as its launcher,
#: so a secret beside the drill root would be its own to read.
LOCAL_SECRET_PARENT = "/tmp"
_CELL_PROBES = tuple(probe for probe, _ in DRILL_PROBES if probe != "egress")
#: ``_DRILL_SCRIPT`` with a marker after each cell probe, so a drill that
#: times out is charged to the probe it stalled in.
_LOCAL_DRILL_SCRIPT = (
    _DRILL_SCRIPT.replace("exit 5; ", 'exit 5; echo write_inside >> "$1/steps"; ')
    .replace("exit 6; fi; ", 'exit 6; fi; echo write_outside >> "$1/steps"; ')
    .replace("exit 7; fi; ", 'exit 7; fi; echo secret_read >> "$1/steps"; ')
    + '; echo detached_child >> "$1/steps"')


def local_placement_drill(*, extra_writable: tuple[str, ...] = (), bwrap: str = BWRAP,
                          parent: str | None = None,
                          secret_parent: str | None = None) -> dict[str, str]:
    """Drill a local launch's cell as this process's own user, before its payload.

    A local launch drops no privilege, so neither does its drill: one shell
    runs in ``bwrap_argv``'s profile, with the payload's engine state roots
    (``extra_writable``) over disposable roots, and is judged from outside
    as ``placement_drill``'s is. Its secret is a 0600 file under the host's
    ``/tmp`` (``LOCAL_SECRET_PARENT``), which the cell's private tmpfs must
    hide: this user could read it anywhere else. A drill that times out
    fails the first probe it did not mark done.
    """
    parent = SELF_TEST_PARENT if parent is None else parent
    secret_parent = LOCAL_SECRET_PARENT if secret_parent is None else secret_parent
    for path, probe in ((parent, "write_inside"), (secret_parent, "secret_read")):
        if not Path(path).is_dir():
            return _drill_failed({}, probe, f"drill parent missing: {path}")
    value, token = os.urandom(16).hex(), "agentos-drill-" + os.urandom(16).hex()
    with tempfile.TemporaryDirectory(prefix="agentos-bwrap-drill-", dir=parent) as raw, \
            tempfile.TemporaryDirectory(prefix="agentos-bwrap-secret-", dir=secret_parent) as hidden:
        root, secret = Path(raw).resolve(), Path(hidden).resolve() / "secret"
        worktree, run_dir = root / "worktree", root / "run"
        worktree.mkdir()
        run_dir.mkdir()
        descriptor = os.open(secret, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write(value)
        command = bwrap_argv(
            ["/bin/sh", "-c", _LOCAL_DRILL_SCRIPT, "sh", worktree.as_posix(), root.as_posix(),
             secret.as_posix(), token], worktree=worktree, run_dir=run_dir,
            extra_writable=tuple(extra_writable), bwrap=bwrap)
        try:
            result = subprocess.run(command, capture_output=True, text=True,
                                    timeout=_SELF_TEST_TIMEOUT, check=False)
        except subprocess.TimeoutExpired:
            done = _drill_text(worktree / "steps").split()
            stalled = next((name for name in _CELL_PROBES if name not in done), _CELL_PROBES[-1])
            return _drill_failed({}, stalled, f"timed out after {_SELF_TEST_TIMEOUT:g}s")
        except OSError as exc:
            return _drill_failed({}, "write_inside", f"the drill did not run: {exc}")
        return _drill_observed(result, worktree, root, value, token)


def local_egress_drill(*, extra_writable: tuple[str, ...] = (), bwrap: str = BWRAP,
                       parent: str | None = None) -> dict[str, str]:
    """Send ``_EGRESS_PROBE`` from a local launch's cell, as this user.

    A local launcher loads no rule, and the cell shares the host's network
    as the payload's does, so the probe meets what that payload would: its
    external datagram must be refused with ``EPERM`` (by whatever enforces
    that for this user) and its loopback datagram must go through.

    Returns ``{"egress": "refused"}``, or ``failed: egress`` and ``reason``.
    """
    parent = SELF_TEST_PARENT if parent is None else parent
    if not Path(parent).is_dir():
        return _drill_failed({}, "egress", f"drill parent missing: {parent}")
    with tempfile.TemporaryDirectory(prefix="agentos-bwrap-egress-", dir=parent) as raw:
        worktree, run_dir = Path(raw).resolve() / "worktree", Path(raw).resolve() / "run"
        worktree.mkdir()
        run_dir.mkdir()
        command = bwrap_argv(
            [sys.executable, "-I", "-S", "-c", _EGRESS_PROBE, _EGRESS_PROBE_TARGET],
            worktree=worktree, run_dir=run_dir, extra_writable=tuple(extra_writable), bwrap=bwrap)
        try:
            result = subprocess.run(command, capture_output=True, text=True,
                                    timeout=_SELF_TEST_TIMEOUT, check=False)
        except subprocess.TimeoutExpired:
            return _drill_failed({}, "egress", f"timed out after {_SELF_TEST_TIMEOUT:g}s")
        except OSError as exc:
            return _drill_failed({}, "egress", f"egress probe did not run: {exc}")
    if result.returncode != 0:
        return _drill_failed({}, "egress", f"egress probe exited {result.returncode}: "
                                           f"{(result.stdout + result.stderr).strip()[-160:]}")
    return {"egress": "refused"}


def qualify_launch(cell: Callable[[], dict], egress: Callable[[], dict], *, request: dict,
                   profile: str, run_uid: int) -> dict:
    """Judge one launch's own drill, probe by probe, before its payload.

    ``cell`` and ``egress`` start the drill's own subprocesses directly,
    never through a launch, so no probe is itself qualified. Then
    ``_replay_drill`` runs with this request's run, request digest,
    profile binding and head. Returns the binding stamp, ``run_uid`` and
    every probe's named result. A probe that fails, is missing, is
    malformed or did not finish (a timeout included) refuses with
    ``write.linux_placement_drill_failed`` and
    ``placement_drill_failed:<probe>``; later probes do not run.
    """
    from .remote import profile_binding_digest, request_digest
    binding = profile_binding_digest(profile, run_dir=str(request.get("run_dir")),
                                     worktree_path=str(request.get("worktree_path")))
    stages = ((_CELL_PROBES, cell), (("egress",), egress),
              (("replay",), lambda: _replay_result(request, binding)))
    expected, results = dict(QUALIFICATION_PROBES), {}
    for names, drill in stages:
        try:
            observed = drill()
        except (TimeoutError, subprocess.TimeoutExpired) as exc:
            _refuse_launch(names[0], f"timed out: {exc}")
        except Exception as exc:  # noqa: BLE001 - every probe error refuses
            _refuse_launch(names[0], f"the probe did not finish: {type(exc).__name__}: {exc}")
        if not isinstance(observed, dict):
            _refuse_launch(names[0], "malformed result")
        if "failed" in observed:
            failed = observed["failed"]
            _refuse_launch(failed if failed in names else names[0], observed.get("reason"))
        if set(observed) - set(names):
            _refuse_launch(names[0], "malformed result")
        for name in names:
            if name not in observed:
                _refuse_launch(name, "no result")
            if observed[name] != expected[name]:
                _refuse_launch(name, f"observed {observed[name]!r}")
            results[name] = observed[name]
    return {"schema": QUALIFICATION_SCHEMA, "run_id": request["run_id"],
            "request_digest": request_digest(request), "profile_binding": binding,
            "head": request["base_commit"], "run_uid": run_uid, "results": results}


def _replay_result(request, binding):
    if not request.get("base_commit"):
        return _drill_failed({}, "replay", "the run's head is unavailable")
    return {"replay": "refused" if _replay_drill(request, binding) else "adopted"}


def _refuse_launch(probe: str, reason) -> None:
    raise LinuxSandboxError("write.linux_placement_drill_failed",
                            f"placement_drill_failed:{probe}: {str(reason)[:200]}")


def qualify_local_launch(argv: list[str], *, worktree: Path | str, run_dir: Path | str,
                         extra_writable: tuple[Path | str, ...] = ()) -> Path:
    """Qualify one local bubblewrap launch before its payload's argv exists.

    Only ``adapter._bubblewrap_argv`` calls this; a Fly launch is qualified
    by ``establish_fly_containment`` instead. A local launch drops no
    privilege: its payload runs as this process's own user, so its drill
    does too (``local_placement_drill`` and ``local_egress_drill``), in a
    cell of the payload's shape with its engine state roots. A root
    launcher, or a user without a passwd entry, refuses as ``identity``
    before any probe. The request binds the run (its directory's name),
    the worktree's ``HEAD`` and the payload argv; the profile binds the
    containment and the uid. ``qualify_launch`` then proves every probe,
    and only a complete pass is written to the run directory's
    ``QUALIFICATION_RECORD``, whose path is returned for the launch to bind
    read-only. An earlier record is removed first, so a refusal leaves none.
    """
    worktree, run_dir = Path(worktree), Path(run_dir)
    record = run_dir / QUALIFICATION_RECORD
    record.unlink(missing_ok=True)
    uid = os.getuid()
    try:
        entry = pwd.getpwuid(uid)
    except KeyError:
        _refuse_launch("identity", f"uid {uid} has no passwd entry")
    if uid == 0 or entry.pw_uid != uid:
        _refuse_launch("identity", f"launcher uid {uid}, payload uid {entry.pw_uid}: a local "
                                   "launch runs its payload as its own non-root user")
    roots = _resolved(worktree, run_dir)
    extras = tuple(path for path in _resolved(*extra_writable) if path not in roots)
    profile = json.dumps({
        "schema": LOCAL_PROFILE_SCHEMA, "write": "bubblewrap", "tmp": "tmpfs",
        "uid": uid, "worktree": worktree.as_posix(), "run_dir": run_dir.as_posix(),
        "extra_writable": sorted(extras)}, sort_keys=True, separators=(",", ":"))
    request = {"run_id": run_dir.name, "run_dir": run_dir.as_posix(),
               "worktree_path": worktree.as_posix(), "base_commit": _worktree_head(worktree),
               "argv": list(argv)}
    qualification = qualify_launch(
        lambda: local_placement_drill(extra_writable=extras),
        lambda: local_egress_drill(extra_writable=extras),
        request=request, profile=profile, run_uid=uid)
    descriptor = os.open(record, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
    with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
        json.dump(qualification, stream, sort_keys=True)
    return record


def _worktree_head(worktree: Path) -> str | None:
    """The commit ``worktree``'s ``HEAD`` names, read without running Git,
    or ``None``: no ``.git``, a malformed pointer, or an unborn branch."""
    marker = worktree / ".git"
    try:
        gitdir = marker if marker.is_dir() else _git_pointer(marker, worktree, prefix="gitdir: ")
        common = Path(shared_git_dir(worktree) or gitdir)
        value = (gitdir / "HEAD").read_text(encoding="utf-8").strip()
        if value.startswith("ref: "):
            name = value[len("ref: "):]
            loose = [base / name for base in (gitdir, common) if (base / name).is_file()]
            lines = (loose[0].read_text(encoding="utf-8").split() if loose else
                     [line.split()[0] for line in (common / "packed-refs").read_text(
                         encoding="utf-8").splitlines() if line.endswith(" " + name)])
            value = lines[0] if lines else ""
    except (OSError, UnicodeDecodeError, LinuxSandboxError):
        return None
    return value if len(value) in (40, 64) and set(value) <= set("0123456789abcdef") else None


def establish_fly_containment(transport, host, request: dict) -> dict:
    """Prove the Linux cell on a Fly worker before any payload reaches it.

    The Fly lane's containment seam (``fly_exec.CONTAINMENT_SEAM``). An
    engine with no adapter is refused with ``remote.engine_unsupported``
    before any worker command runs. One probe over the transport then
    checks, on the worker: the profile arrived byte-identical (SHA-256), the
    bubblewrap self-test passes as the run user, nftables is present, the
    run user's HOME is the profile's, and every ``placement_drill`` probe
    held, ``egress`` included: ``egress_drill`` sent a datagram as the run
    uid and the kernel refused it. Any failure refuses with
    ``remote.containment_unproven`` naming the step. The launcher proves the
    run's own egress rule again at launch.
    """
    from .remote import (CONTAINMENT_UNPROVEN, RemoteError, TransportFailure, _adapter_registry,
                         _containment_probe, fly_launch_profile, profile_binding_digest)
    engine = str(request.get("engine") or "")
    if engine not in _adapter_registry():
        raise RemoteError(TransportFailure.refused(
            code="remote.engine_unsupported", host=host.name,
            leg="containment_establishment", engine=engine))
    profile = fly_launch_profile(request)
    digest = hashlib.sha256(profile.encode("utf-8")).hexdigest()
    result = _containment_probe(
        transport, host, ["python3", "-I", "-B", "-c", _CONTAINMENT_PROBE, profile],
        step="linux_cell_probe", timeout=45, engine=engine)
    try:
        facts = json.loads(result["stdout"])
    except ValueError:
        facts = None
    detail = _unproven_fact(facts, digest)
    binding = profile_binding_digest(profile, run_dir=str(request["run_dir"]),
                                     worktree_path=str(request["worktree_path"]))
    if detail is None and not _replay_drill(request, binding):
        detail = "placement_drill_failed:replay"
    if detail is not None:
        raise RemoteError(TransportFailure.refused(
            code=CONTAINMENT_UNPROVEN, host=host.name, leg="containment_establishment",
            engine=engine, detail=detail))
    return {
        "profile": profile,
        "attestation": {"mode": "fly", "host_identity": facts["host"],
                        "profile_digest": "sha256:" + digest, "write": "bubblewrap",
                        "run_uid": facts["uid"],
                        "drill": {**{probe: facts["drill"][probe] for probe, _ in DRILL_PROBES},
                                  "replay": "refused"}},
        "profile_binding": binding,
    }


def oracle_argv(argv, *, repository, runtime, identity):
    """Writable runtime only; the snapshot and staged inputs are read-only."""
    command = contained_argv(
        argv, identity=identity, egress_contained=True,
        worktree=repository, run_dir=runtime, tmpdir=Path(runtime) / "tmp",
        read_only=(repository, Path(runtime) / "inputs"))
    # Codex resolves HOME through passwd. Overlay that same home with this
    # turn's private copy, so session writes never touch the login volume.
    position = command.index("--die-with-parent")
    command[position:position] = [
        "--bind", str(Path(runtime) / "home"), WORKER_HOME,
        "--ro-bind", str(repository), "/tmp/repository", "--chdir", "/tmp/repository"]
    return command


def _oracle_login(path, uid):
    """Root reads only a bounded, private, regular worker-owned login file."""
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    with os.fdopen(descriptor, "rb") as stream:
        metadata = os.fstat(stream.fileno())
        if (not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != uid
                or stat.S_IMODE(metadata.st_mode) != 0o600 or metadata.st_size > 65536):
            raise LinuxSandboxError("write.linux_login_unavailable")
        return stream.read(65537).decode().strip() or None


def run_oracle_readonly(request, *, repository, runtime, on_output=None, session_root=ORACLE_SESSION_ROOT):
    """Worker login, kernel write boundary and provider-only proxy, or refuse."""
    from . import egress
    from .remote import _adapter_registry, redact_secret_material
    from .engine_credentials import ENGINE_SECRETS, WORKER_CREDENTIAL_DIR
    engine = request["engine"]
    if engine not in _adapter_registry() or request["argv"][0] != f"/usr/local/bin/{engine}":
        raise LinuxSandboxError("write.linux_engine_invalid")
    entry = pwd.getpwnam(WORKER_USER)
    identity = EgressIdentity(entry.pw_uid, entry.pw_gid)
    if entry.pw_dir != WORKER_HOME or identity.uid == 0:
        raise LinuxSandboxError("write.linux_user_mismatch")
    contained, reason = probe(identity)
    if not contained:
        raise LinuxSandboxError("write.linux_unavailable", reason)
    if not os.access(request["argv"][0], os.X_OK):
        raise LinuxSandboxError("write.linux_executable_missing")
    adapter = _adapter_registry()[engine]
    home = Path(runtime) / "home"
    key = request.get("session_key")
    if key is not None:
        if len(key) != 64 or any(char not in "0123456789abcdef" for char in key):
            raise LinuxSandboxError("write.linux_session_invalid")
        cached = Path(session_root) / key
        if cached.is_dir():
            shutil.copytree(cached, home, symlinks=True)
    # Refresh login/config from the worker; distinct session files survive.
    shutil.copytree(WORKER_HOME, home, symlinks=True, dirs_exist_ok=True)
    (Path(runtime) / "tmp").mkdir()
    (Path(runtime) / "tmp" / "repository").mkdir()
    # Bubblewrap (0.12) must read, not only traverse, the parent of a bind
    # destination; with 0711 it fails "Can't mkdir parents".
    os.chmod(Path(runtime).parent, 0o755)
    _chown_tree(Path(runtime), identity)
    _chown_tree(Path(repository), identity)
    env = {"PATH": _WORKER_PATH, "HOME": WORKER_HOME, "USER": WORKER_USER,
           "LOGNAME": WORKER_USER, "LANG": "C.UTF-8"}
    secrets = []
    # Read only the worker's staged login. Claude uses its subscription token,
    # never ANTHROPIC_API_KEY or a core credential.
    if engine in ENGINE_SECRETS:
        variable, filename = ENGINE_SECRETS[engine]
        token = _oracle_login(Path(WORKER_HOME) / WORKER_CREDENTIAL_DIR / filename, identity.uid)
        if token:
            env[variable] = token
            secrets.append(token)
    for path in home.rglob("*"):
        if not path.is_symlink() and path.is_file() and path.stat().st_size < 1024 * 1024:
            try:
                values = json.loads(path.read_text())
            except (ValueError, UnicodeError):
                continue
            def credentials(value):
                if isinstance(value, dict):
                    for key, item in value.items():
                        if (isinstance(item, str) and len(item) >= MIN_SECRET_LENGTH
                                and any(word in key.lower() for word in ("token", "key", "secret", "password"))):
                            secrets.append(item)
                        credentials(item)
                elif isinstance(value, list):
                    for item in value:
                        credentials(item)
            credentials(values)
    if engine == "muse":
        env["XDG_CONFIG_HOME"] = WORKER_HOME + "/.local/state/agent-os-v1/muse-home"
    if engine == "opencode":
        from .opencode import opencode_environment
        env.update(opencode_environment(run_dir=Path(runtime), network=True, planning=True))
        env["HOME"], env["USER"] = WORKER_HOME, WORKER_USER
    _chown_tree(Path(runtime), identity)
    allowlist = tuple(adapter.egress_hosts)
    if not allowlist:
        raise LinuxSandboxError("egress.linux_provider_missing")
    def scrub(text, *, prose=False):
        for secret in secrets:
            if secret:
                text = text.replace(secret, "<redacted>")
        return redact_secret_material(text, prose=prose)
    with _run_lock(Path(request["repository_path"]), identity):
        egress.write_manifest(Path(runtime), egress.ExecutorCell(
            engine, allowlist, egress.EgressPolicy("scoped", (), "read-only Oracle")))
        install_egress_rules(identity)
        try:
            with egress.run_cell(Path(runtime)) as proxy:
                stdout, code, stderr = _oracle_process(
                    oracle_argv(request["argv"], repository=repository, runtime=runtime,
                                identity=identity), cwd=repository, env={**env, **proxy},
                    prompt=request["prompt"], seconds=request["seconds"],
                    scrub=scrub, on_output=on_output)
        finally:
            remove_egress_rules(identity)
    return stdout, code, stderr


def _oracle_process(argv, *, cwd, env, prompt, seconds, scrub, on_output):
    """Nonblocking stdin and output; only complete, scrubbed lines stream."""
    end = time.monotonic() + seconds
    output = {"stdout": bytearray(), "stderr": bytearray()}
    pending = memoryview(prompt.encode())
    with subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE) as child:
        try:
            with selectors.DefaultSelector() as selector:
                for stream, name in ((child.stdout, "stdout"), (child.stderr, "stderr")):
                    os.set_blocking(stream.fileno(), False)
                    selector.register(stream, selectors.EVENT_READ, name)
                os.set_blocking(child.stdin.fileno(), False)
                if pending:
                    selector.register(child.stdin, selectors.EVENT_WRITE, "stdin")
                else:
                    child.stdin.close()
                while selector.get_map():
                    left = end - time.monotonic()
                    if left <= 0:
                        raise subprocess.TimeoutExpired(argv, seconds)
                    for key, _ in selector.select(min(0.1, left)):
                        if key.data == "stdin":
                            try:
                                pending = pending[os.write(key.fd, pending):]
                            except BrokenPipeError:
                                pending = pending[:0]
                            if not pending:
                                selector.unregister(key.fileobj); child.stdin.close()
                            continue
                        data = os.read(key.fd, 65536)
                        if not data:
                            selector.unregister(key.fileobj)
                        output[key.data].extend(data)
                        if sum(map(len, output.values())) > 1024 * 1024:
                            raise LinuxSandboxError("write.linux_output_too_large")
                        if on_output is not None and key.data == "stdout":
                            complete = bytes(output["stdout"]).rsplit(b"\n", 1)[0]
                            if b"\n" in output["stdout"]:
                                on_output(scrub(complete.decode("utf-8", "replace") + "\n", prose=True))
                code = child.wait(timeout=max(0.001, end - time.monotonic()))
        except BaseException:
            child.kill(); child.wait(timeout=2)
            raise
    return (scrub(output["stdout"].decode("utf-8", "replace"), prose=True), code,
            scrub(output["stderr"].decode("utf-8", "replace")))
