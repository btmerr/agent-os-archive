"""Digest-bound OCI execution cell for one :class:`JobEnvelope` (Linux).

This module is pure configuration assembly: it turns one validated
JobEnvelope plus its prepared, content-addressed host inputs into a
deterministic, closed OCI runtime specification (the runc ``config.json``
shape). It never invokes a shell, never starts a container, and never
touches the network; dispatch, output capture, and receipts belong to a
later mission. Every binding check here fails closed *before* any payload
could launch: a changed image digest, a changed repository snapshot, a
wrong workspace or run identity, a non-normalized or symlinked mount root,
a missing/changed/extra input artifact, or an unbounded resource limit each
raises :class:`CellRefusal` naming the exact mismatch.

The emitted specification confines the payload with:

- a read-only image root and a read-only repository snapshot mount;
- writable mounts for ONLY the dedicated workspace, run directory, scratch
  directory, and declared empty (tmpfs) runtime paths;
- a dedicated unprivileged user (UID/GID 10001, no supplementary groups);
- zero Linux capabilities, ``noNewPrivileges``, a closed default-deny
  seccomp allowlist, isolated PID/mount/user/IPC/UTS/network namespaces,
  and restricted procfs (``hidepid=2`` plus masked/read-only paths);
- finite cgroup CPU, memory, process-count, and I/O limits.

The image side of this boundary is ``tools/fly-stage1/Dockerfile``; the
runtime drill is ``tools/fly-stage1/attack_checklist.sh``.
"""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Sequence

from ..execution_contract import JobEnvelope, canonical_json_bytes


class CellRefusal(ValueError):
    """A fail-closed pre-launch refusal; ``code`` names the exact mismatch."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


CELL_UID = 10001
CELL_GID = 10001

# Container mount points. The image ships these as empty directories; the
# cell binds the prepared host roots onto them. Nothing else is mounted.
REPO_MOUNT = "/repo"
WORKSPACE_MOUNT = "/work"
RUN_DIR_MOUNT = "/run/cell"
SCRATCH_MOUNT = "/scratch"
INPUTS_MOUNT = "/inputs"

_RESERVED_CONTAINER_PATHS = (
    "/", "/proc", "/dev", REPO_MOUNT, WORKSPACE_MOUNT, RUN_DIR_MOUNT,
    SCRATCH_MOUNT, INPUTS_MOUNT,
)

# Closed launch-limit contract. Every field is required, integral, positive,
# and finite (at or below its cap); anything else refuses before dispatch.
LIMIT_CAPS = {
    "cpu_millicores": 64_000,           # 64 CPUs
    "memory_bytes": 64 * 1024**3,       # 64 GiB
    "pids_max": 8_192,
    "io_weight": 1_000,                 # OCI blockIO weight range is 10..1000
}
_IO_WEIGHT_FLOOR = 10

_CPU_PERIOD_MICROS = 100_000

_EMPTY_RUNTIME_TMPFS_BYTES = 256 * 1024**2

# Fixed, credential-free process environment. Callers may add variables via
# ``extra_env`` but credential-shaped names are refused.
_FIXED_ENV = (
    "PATH=/usr/local/bin:/usr/bin:/bin",
    "HOME=/provider-home",
    "TMPDIR=" + SCRATCH_MOUNT,
)
_CREDENTIAL_NAME_MARKERS = (
    "TOKEN", "SECRET", "PASSWORD", "CREDENTIAL", "API_KEY", "_KEY",
    "ANTHROPIC", "OPENAI", "AWS_", "GITHUB_", "FLY_", "DOCKER_",
)

_SHELL_BASENAMES = frozenset({
    "sh", "bash", "dash", "ash", "zsh", "ksh", "csh", "tcsh", "fish",
})

_INPUT_DOMAIN = "agentos.candidate-artifact.v1"

# Closed seccomp allowlist: the default action is ERRNO(EPERM) and only the
# syscalls below are allowed. Everything privilege-, namespace-, mount-,
# tracing-, keyring-, module-, clock-, or eBPF-shaped is absent by design
# (mount, umount2, pivot_root, chroot, setns, unshare, ptrace,
# process_vm_readv/writev, keyctl, bpf, perf_event_open, init_module,
# reboot, sethostname, settimeofday, iopl, userfaultfd, io_uring_*, setuid
# and friends, and the SysV IPC family).
SECCOMP_ALLOWED_SYSCALLS = (
    "accept", "accept4", "access", "alarm", "arch_prctl", "bind", "brk",
    "capget", "chdir", "chmod", "chown", "clock_getres", "clock_gettime",
    "clock_nanosleep", "clone", "clone3", "close", "close_range", "connect",
    "copy_file_range", "creat", "dup", "dup2", "dup3", "epoll_create",
    "epoll_create1", "epoll_ctl", "epoll_pwait", "epoll_pwait2",
    "epoll_wait", "eventfd", "eventfd2", "execve", "execveat", "exit",
    "exit_group", "faccessat", "faccessat2", "fadvise64", "fallocate",
    "fchdir", "fchmod", "fchmodat", "fchmodat2", "fchown", "fchownat",
    "fcntl", "fdatasync", "flock", "fork", "fstat", "fstatfs", "fsync",
    "ftruncate", "futex", "futimesat", "getcwd", "getdents", "getdents64",
    "getegid", "geteuid", "getgid", "getgroups", "getitimer", "getpeername",
    "getpgid", "getpgrp", "getpid", "getppid", "getpriority", "getrandom",
    "getresgid", "getresuid", "getrlimit", "getrusage", "getsid",
    "getsockname", "getsockopt", "gettid", "gettimeofday", "getuid",
    "getxattr", "inotify_add_watch", "inotify_init", "inotify_init1",
    "inotify_rm_watch", "ioctl", "kill", "lchown", "lgetxattr", "link",
    "linkat", "listen", "listxattr", "llistxattr", "lseek", "lstat",
    "madvise", "memfd_create", "mincore", "mkdir", "mkdirat", "mmap",
    "mprotect", "mremap", "msync", "munmap", "nanosleep", "newfstatat",
    "open", "openat", "openat2", "pause", "pidfd_open", "pidfd_send_signal",
    "pipe", "pipe2", "poll", "ppoll", "prctl", "pread64", "preadv",
    "preadv2", "prlimit64", "pselect6", "pwrite64", "pwritev", "pwritev2",
    "read", "readlink", "readlinkat", "readv", "recvfrom", "recvmmsg",
    "recvmsg", "rename", "renameat", "renameat2", "restart_syscall",
    "rmdir", "rseq", "rt_sigaction", "rt_sigpending", "rt_sigprocmask",
    "rt_sigqueueinfo", "rt_sigreturn", "rt_sigsuspend", "rt_sigtimedwait",
    "sched_getaffinity", "sched_getparam", "sched_getscheduler",
    "sched_yield", "select", "sendfile", "sendmmsg", "sendmsg", "sendto",
    "set_robust_list", "set_tid_address", "setitimer", "setpgid",
    "setpriority", "setrlimit", "setsid", "setsockopt", "shutdown",
    "sigaltstack", "signalfd", "signalfd4", "socket", "socketpair",
    "splice", "stat", "statfs", "statx", "symlink", "symlinkat", "sync",
    "sync_file_range", "syncfs", "sysinfo", "tee", "tgkill", "time",
    "timer_create", "timer_delete", "timer_getoverrun", "timer_gettime",
    "timer_settime", "timerfd_create", "timerfd_gettime", "timerfd_settime",
    "times", "tkill", "truncate", "umask", "uname", "unlink", "unlinkat",
    "utime", "utimensat", "utimes", "vfork", "wait4", "waitid", "write",
    "writev",
)

_MASKED_PATHS = (
    "/proc/acpi", "/proc/asound", "/proc/interrupts", "/proc/kcore",
    "/proc/keys", "/proc/latency_stats", "/proc/sched_debug", "/proc/scsi",
    "/proc/timer_list", "/proc/timer_stats", "/sys/firmware",
    "/sys/devices/virtual/powercap",
)
_READONLY_PATHS = (
    "/proc/bus", "/proc/fs", "/proc/irq", "/proc/sys",
    "/proc/sysrq-trigger",
)


@dataclass(frozen=True)
class PreparedInputs:
    """The provisioner-prepared host material for exactly one launch.

    ``image_digest`` is the digest the image root was unpacked from;
    ``repository_snapshot_digest`` is the Git identity the snapshot was
    checked out at. ``workspace_id`` and ``run_id`` are the identities the
    provisioner stamped when it created the dedicated directories. The
    launcher refuses any disagreement with the JobEnvelope.
    ``input_artifacts`` maps each content digest to its host file path;
    ``host_uid``/``host_gid`` name the dedicated unprivileged host account
    the user namespace maps onto.
    """

    image_root: Path
    image_digest: str
    repository_snapshot: Path
    repository_snapshot_digest: str
    workspace: Path
    workspace_id: str
    run_dir: Path
    run_id: str
    scratch: Path
    input_artifacts: Mapping[str, Path]
    host_uid: int
    host_gid: int


def input_artifact_digest(data: bytes) -> str:
    """Content digest for one launch input (candidate-artifact domain)."""
    material = _INPUT_DOMAIN.encode("ascii") + b"\x00" + data
    return "sha256:" + hashlib.sha256(material).hexdigest()


def _normalized_absolute(raw: object, where: str) -> str:
    path = os.fspath(raw) if isinstance(raw, (str, os.PathLike)) else ""
    if (not path or not path.startswith("/") or "\x00" in path
            or os.path.normpath(path) != path):
        raise CellRefusal(f"cell.{where}.unsafe_path")
    return path


def _mount_root(raw: object, where: str, *, want_dir: bool = True) -> str:
    """Validate one host mount root: absolute, normalized, real, no symlink."""
    path = _normalized_absolute(raw, where)
    if not os.path.exists(path):
        raise CellRefusal(f"cell.{where}.missing")
    if os.path.realpath(path) != path:
        raise CellRefusal(f"cell.{where}.symlink_escape")
    if want_dir != os.path.isdir(path):
        raise CellRefusal(f"cell.{where}.wrong_kind")
    return path


def _verify_identity_bindings(envelope: JobEnvelope,
                              inputs: PreparedInputs) -> None:
    if envelope.approved_mission["platform_requirement"]["os"] != "linux":
        raise CellRefusal("cell.platform_not_linux")
    if inputs.image_digest != envelope.image_digest:
        raise CellRefusal("cell.image_digest_mismatch")
    if inputs.repository_snapshot_digest != envelope.base_snapshot:
        raise CellRefusal("cell.repository_snapshot_mismatch")
    if inputs.workspace_id != envelope.workspace_id:
        raise CellRefusal("cell.workspace_identity_mismatch")
    if inputs.run_id != envelope.run_id:
        raise CellRefusal("cell.run_identity_mismatch")
    for name in ("host_uid", "host_gid"):
        value = getattr(inputs, name)
        if type(value) is not int or value <= 0:
            raise CellRefusal(f"cell.{name}.invalid")


def _verify_input_artifacts(envelope: JobEnvelope,
                            inputs: PreparedInputs) -> dict[str, str]:
    """Return digest -> validated host path for exactly the declared inputs."""
    declared = set(envelope.input_artifact_digests)
    supplied = set(inputs.input_artifacts)
    for digest in sorted(declared - supplied):
        raise CellRefusal(f"cell.input_artifact_missing:{digest}")
    for digest in sorted(supplied - declared):
        raise CellRefusal(f"cell.input_artifact_extra:{digest}")
    verified: dict[str, str] = {}
    for digest in sorted(declared):
        path = _mount_root(inputs.input_artifacts[digest],
                           "input_artifact", want_dir=False)
        with open(path, "rb") as handle:
            data = handle.read()
        if input_artifact_digest(data) != digest:
            raise CellRefusal(f"cell.input_artifact_changed:{digest}")
        verified[digest] = path
    return verified


def _verify_mount_roots(inputs: PreparedInputs) -> dict[str, str]:
    roots = {
        "image_root": _mount_root(inputs.image_root, "image_root"),
        "repository_snapshot": _mount_root(inputs.repository_snapshot,
                                           "repository_snapshot"),
        "workspace": _mount_root(inputs.workspace, "workspace"),
        "run_dir": _mount_root(inputs.run_dir, "run_dir"),
        "scratch": _mount_root(inputs.scratch, "scratch"),
    }
    values = list(roots.values())
    for index, outer in enumerate(values):
        for inner in values[index + 1:]:
            if (outer == inner or inner.startswith(outer + "/")
                    or outer.startswith(inner + "/")):
                raise CellRefusal("cell.mount_roots_overlap")
    return roots


def _verify_limits(limits: object) -> dict[str, int]:
    if not isinstance(limits, Mapping):
        raise CellRefusal("cell.limits.not_object")
    for name in sorted(set(limits) - set(LIMIT_CAPS)):
        raise CellRefusal(f"cell.limits.unsupported:{name}")
    verified: dict[str, int] = {}
    for name, cap in LIMIT_CAPS.items():
        if name not in limits:
            raise CellRefusal(f"cell.limits.missing:{name}")
        value = limits[name]
        if type(value) is not int or value <= 0:
            raise CellRefusal(f"cell.limits.invalid:{name}")
        if value > cap:
            raise CellRefusal(f"cell.limits.unbounded:{name}")
        verified[name] = value
    if verified["io_weight"] < _IO_WEIGHT_FLOOR:
        raise CellRefusal("cell.limits.invalid:io_weight")
    return verified


def _verify_payload_argv(payload_argv: object) -> list[str]:
    if (not isinstance(payload_argv, Sequence)
            or isinstance(payload_argv, (str, bytes)) or not payload_argv):
        raise CellRefusal("cell.payload.invalid_argv")
    argv = list(payload_argv)
    for item in argv:
        if not isinstance(item, str) or "\x00" in item:
            raise CellRefusal("cell.payload.invalid_argv")
    if not argv[0].startswith("/") or os.path.normpath(argv[0]) != argv[0]:
        raise CellRefusal("cell.payload.relative_executable")
    if os.path.basename(argv[0]) in _SHELL_BASENAMES:
        raise CellRefusal("cell.payload.shell_refused")
    return argv


def _verify_env(extra_env: Mapping[str, str] | None) -> list[str]:
    env = list(_FIXED_ENV)
    items = dict(extra_env or {})
    if any(not isinstance(name, str) for name in items):
        raise CellRefusal("cell.env.invalid")
    for name in sorted(items):
        value = items[name]
        if (not name.isidentifier() or not isinstance(value, str)
                or "\x00" in value):
            raise CellRefusal("cell.env.invalid")
        upper = name.upper()
        if any(marker in upper for marker in _CREDENTIAL_NAME_MARKERS):
            raise CellRefusal(f"cell.env.credential_shaped:{name}")
        env.append(f"{name}={value}")
    return env


def _verify_empty_runtime_paths(paths: Sequence[object]) -> list[str]:
    verified: list[str] = []
    for raw in paths:
        path = _normalized_absolute(raw, "empty_runtime_path")
        for reserved in _RESERVED_CONTAINER_PATHS:
            if path == reserved or (reserved != "/"
                                    and path.startswith(reserved + "/")):
                raise CellRefusal(f"cell.empty_runtime_path.reserved:{path}")
        if path in verified:
            raise CellRefusal(f"cell.empty_runtime_path.duplicate:{path}")
        verified.append(path)
    return sorted(verified)


def _bind(destination: str, source: str, options: tuple[str, ...]) -> dict:
    return {"destination": destination, "type": "bind", "source": source,
            "options": ["rbind", *options]}


def _tmpfs(destination: str, size: int, options: tuple[str, ...]) -> dict:
    return {"destination": destination, "type": "tmpfs", "source": "tmpfs",
            "options": [*options, "mode=0700", f"size={size}",
                        f"uid={CELL_UID}", f"gid={CELL_GID}"]}


def _mounts(roots: Mapping[str, str], artifacts: Mapping[str, str],
            empty_paths: Sequence[str]) -> list[dict]:
    mounts = [
        {"destination": "/proc", "type": "proc", "source": "proc",
         "options": ["nosuid", "noexec", "nodev", "hidepid=2"]},
        {"destination": "/dev", "type": "tmpfs", "source": "tmpfs",
         "options": ["nosuid", "noexec", "strictatime", "mode=755",
                     "size=65536k"]},
        {"destination": "/dev/shm", "type": "tmpfs", "source": "shm",
         "options": ["nosuid", "noexec", "nodev", "mode=1777",
                     "size=67108864"]},
        _bind(REPO_MOUNT, roots["repository_snapshot"],
              ("ro", "nosuid", "nodev")),
        _bind(WORKSPACE_MOUNT, roots["workspace"], ("rw", "nosuid", "nodev")),
        _bind(RUN_DIR_MOUNT, roots["run_dir"],
              ("rw", "nosuid", "nodev", "noexec")),
        _bind(SCRATCH_MOUNT, roots["scratch"], ("rw", "nosuid", "nodev")),
    ]
    for digest in sorted(artifacts):
        destination = f"{INPUTS_MOUNT}/{digest.replace(':', '-')}"
        mounts.append(_bind(destination, artifacts[digest],
                            ("ro", "nosuid", "nodev", "noexec")))
    for path in empty_paths:
        mounts.append(_tmpfs(path, _EMPTY_RUNTIME_TMPFS_BYTES,
                             ("nosuid", "nodev")))
    return mounts


def _seccomp() -> dict:
    return {
        "defaultAction": "SCMP_ACT_ERRNO",
        "defaultErrnoRet": 1,  # EPERM
        "architectures": ["SCMP_ARCH_X86_64", "SCMP_ARCH_AARCH64"],
        "syscalls": [{"names": list(SECCOMP_ALLOWED_SYSCALLS),
                      "action": "SCMP_ACT_ALLOW"}],
    }


def build_launch_specification(
    envelope: JobEnvelope,
    inputs: PreparedInputs,
    *,
    payload_argv: Sequence[str],
    limits: Mapping[str, int],
    empty_runtime_paths: Sequence[str] = ("/provider-home", "/tmp"),
    extra_env: Mapping[str, str] | None = None,
) -> dict:
    """Assemble the closed OCI runtime specification for one launch.

    Raises :class:`CellRefusal` naming the exact mismatch before any
    payload could dispatch. The returned dict is deterministic: identical
    envelope and inputs yield an identical specification.
    """
    if not isinstance(envelope, JobEnvelope):
        raise CellRefusal("cell.envelope.invalid")
    _verify_identity_bindings(envelope, inputs)
    roots = _verify_mount_roots(inputs)
    artifacts = _verify_input_artifacts(envelope, inputs)
    verified_limits = _verify_limits(limits)
    argv = _verify_payload_argv(payload_argv)
    env = _verify_env(extra_env)
    empty_paths = _verify_empty_runtime_paths(empty_runtime_paths)

    return {
        "ociVersion": "1.1.0",
        "hostname": "agentos-cell",
        "root": {"path": roots["image_root"], "readonly": True},
        "process": {
            "terminal": False,
            "user": {"uid": CELL_UID, "gid": CELL_GID, "additionalGids": []},
            "args": argv,
            "env": env,
            "cwd": WORKSPACE_MOUNT,
            "capabilities": {"bounding": [], "effective": [],
                             "inheritable": [], "permitted": [],
                             "ambient": []},
            "noNewPrivileges": True,
            "rlimits": [{"type": "RLIMIT_NOFILE", "hard": 4096,
                         "soft": 4096}],
        },
        "mounts": _mounts(roots, artifacts, empty_paths),
        "annotations": {
            "org.agentos.image-digest": envelope.image_digest,
            "org.agentos.job-envelope": envelope.identity,
            "org.agentos.repository-snapshot": envelope.base_snapshot,
            "org.agentos.run-id": envelope.run_id,
            "org.agentos.workspace-id": envelope.workspace_id,
        },
        "linux": {
            "namespaces": [{"type": kind} for kind in
                           ("pid", "ipc", "uts", "mount", "user", "network")],
            "uidMappings": [{"containerID": CELL_UID,
                             "hostID": inputs.host_uid, "size": 1}],
            "gidMappings": [{"containerID": CELL_GID,
                             "hostID": inputs.host_gid, "size": 1}],
            "resources": {
                "cpu": {
                    "quota": verified_limits["cpu_millicores"]
                    * (_CPU_PERIOD_MICROS // 1000),
                    "period": _CPU_PERIOD_MICROS,
                },
                "memory": {"limit": verified_limits["memory_bytes"],
                           "swap": verified_limits["memory_bytes"]},
                "pids": {"limit": verified_limits["pids_max"]},
                "blockIO": {"weight": verified_limits["io_weight"]},
            },
            "seccomp": _seccomp(),
            "maskedPaths": list(_MASKED_PATHS),
            "readonlyPaths": list(_READONLY_PATHS),
        },
    }


def launch_specification_bytes(*args, **kwargs) -> bytes:
    """The canonical byte encoding of :func:`build_launch_specification`."""
    return canonical_json_bytes(build_launch_specification(*args, **kwargs))
