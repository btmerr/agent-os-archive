# vendored: agent-os agent_os/operator_delivery.py LocalVerificationRunner —
# workspace writer replaced by plain files in the run directory.
"""Contained verification: run the mission's real commands in the worktree.

Model claims are never evidence. Each command's observed exit code, duration,
output, and effective containment profile are recorded; the Evidence node
carries the observation and points at the full output files.

Repository-controlled verification code runs under macOS Seatbelt, not merely
a sanitized environment. It can read the exact candidate, Git metadata, bound
dependencies, and system toolchain; only fresh scratch is writable. Candidate
and Git identities are checked before and after execution. Network needs an
explicit digest-bound grant; unsupported hosts fail closed.
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
import ctypes
import hashlib
import ipaddress
import json
import logging
import os
import platform
from pathlib import Path, PurePosixPath
import re
import resource
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
from typing import NamedTuple

from ..git_inspection import (
    READ_ONLY_CONFIG as _GIT_CONFIG, READ_ONLY_ENV, GitInspectionError,
    capture as git_capture, hardened_config, trusted_git_executable,
)
from ..policy import get_bool, get_int
from ..seam_trace import SINK_ENV, collect_sink, lane_trace_payload

SANDBOX_EXEC = "/usr/bin/sandbox-exec"
VERIFICATION_CONTAINMENT_ENV = "AGENTOS_VERIFICATION_CONTAINMENT"
MACHINE_CELL_PROVIDER = "machine-cell"
CONTAINMENT_MARKER_ENV = "AGENTOS_VERIFICATION_CONTAINED"
CONTAINMENT_PROFILE_ENV = "AGENTOS_VERIFICATION_PROFILE"
CONTAINMENT_PROFILE_VERSION = "supervisor-tree-v1"
_COMMAND_LINE_TOOLS = Path("/Library/Developer/CommandLineTools")
SAFE_ENV = {
    "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin",
    "LC_ALL": "C",
    "GIT_TERMINAL_PROMPT": "0",
    "PYTHONDONTWRITEBYTECODE": "1",
    **(
        {"DEVELOPER_DIR": _COMMAND_LINE_TOOLS.as_posix()}
        if (_COMMAND_LINE_TOOLS / "usr/bin/git").is_file() else {}
    ),
}
# Identity and attestation probes have no elapsed-time failure verdict.
# The mission-level VERIFYING watchdog reports a long-running effort without
# mutating its state; only the probe's actual exit or invalid output can fail
# verification. This keeps host load from becoming a candidate defect.
MAX_TAIL_BYTES = 8192
MAX_CAPTURE_BYTES = 1_048_576
TERM_GRACE_SECONDS = 1.0
POST_KILL_REAP_SECONDS = 1.0
EXPANDED_VERIFICATION_RECEIPT_SCHEMA = "verification-receipt.v3"
VERIFICATION_RECEIPT_SCHEMA = "verification-receipt.v4"
VERIFICATION_RECEIPT_SCHEMAS = frozenset({
    EXPANDED_VERIFICATION_RECEIPT_SCHEMA,
    VERIFICATION_RECEIPT_SCHEMA,
})
_SYSTEM_READ_ROOTS = (
    "/usr/bin", "/usr/lib", "/usr/libexec", "/usr/sbin", "/usr/share",
    "/bin", "/sbin", "/System", "/Library/Apple",
)
_MUTABLE_TOOL_ROOTS = ("/opt/homebrew/bin", "/usr/local/bin")
_READABLE_DEVICES = ("/dev/null", "/dev/random", "/dev/urandom")
_SYSTEM_MIME_TYPE_FILES = (
    "/etc/mime.types",
    "/etc/httpd/mime.types",
    "/etc/httpd/conf/mime.types",
    "/etc/apache/mime.types",
    "/etc/apache2/mime.types",
    "/usr/local/etc/httpd/conf/mime.types",
    "/usr/local/lib/netscape/mime.types",
    "/usr/local/etc/mime.types",
)
_GIT = "/usr/bin/git"
_GIT_ENV = {
    "PATH": "/usr/bin:/bin", "LC_ALL": "C",
    "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0",
}


def lane_pythonpath_entries(worktree: Path) -> tuple[str, str]:
    """The canonical PYTHONPATH entries for running a test lane against
    ``worktree``: its own root, then its ``tests/`` directory, in that
    order — candidate paths only, nothing ambient.

    This is the one contract every consumer that resolves test-module
    imports for a tree under test shares: tools/test_gate.py, contained
    verification's sealed child env, and the prospective-merge-gate
    reverify child. A lane that bare-imports a sibling test module (no
    ``tests.`` prefix) only resolves when its runner's PYTHONPATH carries
    the ``tests/`` entry this returns.
    """
    root = Path(worktree)
    return (root.as_posix(), (root / "tests").as_posix())


def scrub_and_passthrough_env(
    scratch: Path, *, developer_directory: Path | None = None,
    worktree: Path | None = None,
) -> dict[str, str]:
    """The scrub-and-passthrough contract every verification-shaped child
    gets: a fixed PATH/LC_ALL base, HOME/TMPDIR bound to ``scratch`` so git
    identity and test fixtures that create real repositories land in a
    throwaway tree instead of the operator's actual home, and DEVELOPER_DIR
    passed through so nested ``/usr/bin/git`` shims resolve. When
    ``worktree`` is given, PYTHONPATH contains the candidate root. Only
    Agent OS's own test lanes add tests/ for their legacy sibling imports;
    foreign test packages must not shadow installed application packages.

    Shared by contained verification (:func:`_child_env` layers sandbox-only
    containment facts on top) and the prospective-merge-gate reverify child
    in ``deliver.py``, which is not itself sandboxed but must still conform
    to this same base contract.
    """
    env = {
        **SAFE_ENV,
        "PATH": _child_path(),
        "HOME": scratch.as_posix(),
        "TMPDIR": scratch.as_posix(),
        "xcrun_db": (scratch / "xcrun_db").as_posix(),
        "xcrun_nocache": "1",
        "XDG_CACHE_HOME": (scratch / "cache").as_posix(),
        "COVERAGE_FILE": (scratch / ".coverage").as_posix(),
        "HYPOTHESIS_STORAGE_DIRECTORY": (scratch / "hypothesis").as_posix(),
        "MYPY_CACHE_DIR": (scratch / "mypy-cache").as_posix(),
        "PYTHONPYCACHEPREFIX": (scratch / "python-cache").as_posix(),
        "PYTEST_ADDOPTS": "-p no:cacheprovider",
        "RUFF_CACHE_DIR": (scratch / "ruff-cache").as_posix(),
    }
    # Prefer the Command Line Tools closure, exactly like the trusted git
    # env: when xcode-select points at a full Xcode.app, its libxcrun sits
    # outside the sandbox's read roots and every git the verified tests
    # spawn dies with a dlopen failure (2026-07-28: five missions failed
    # verification this way after Xcode became the selected developer dir).
    developer = developer_directory or _nested_developer_directory()
    if developer is not None:
        env["DEVELOPER_DIR"] = developer.as_posix()
    python_user_base = _host_python_user_base()
    if python_user_base is not None:
        # HOME is deliberately rebound to scratch, but Python derives its
        # user-site path from HOME unless PYTHONUSERBASE preserves the
        # trusted interpreter's observed package root.  Recompose reverify
        # is not otherwise given contained verification's dependency probe,
        # so omitting this made repository dependencies disappear only at
        # the final merge gate.
        env["PYTHONUSERBASE"] = python_user_base
    if worktree is not None:
        paths = lane_pythonpath_entries(worktree) if (
            worktree / "agentos" / "__init__.py").is_file() else (worktree.as_posix(),)
        env["PYTHONPATH"] = os.pathsep.join(paths)
    return env


def _child_env(
    scratch: Path, *, python_user_base: str | None = None,
    additions: dict[str, str] | None = None,
    developer_directory: Path | None = None,
    worktree: Path | None = None,
) -> dict[str, str]:
    """Build the restricted environment with current gate policy values."""
    env = scrub_and_passthrough_env(
        scratch, developer_directory=developer_directory, worktree=worktree,
    )
    env["AGENTOS_GATE_LOAD_SCALING"] = (
        "1" if get_bool("gate.load_scaling") else "0"
    )
    if python_user_base:
        env["PYTHONUSERBASE"] = python_user_base
    if additions:
        env.update(additions)
    # These are containment facts, not dependency configuration. Keep them
    # pinned even if a future dependency context grows overlapping keys.
    env["AGENTOS_STATE_ROOT"] = (scratch / "state").as_posix()
    env["AGENTOS_DISK_FLOOR_BYTES"] = "0"
    env[CONTAINMENT_MARKER_ENV] = "1"
    env[CONTAINMENT_PROFILE_ENV] = CONTAINMENT_PROFILE_VERSION
    return env


def _legacy_verification_containment() -> bool:
    """Whether this process inherited the pre-supervisor-tree profile."""
    return (
        os.environ.get(CONTAINMENT_MARKER_ENV) == "1"
        and os.environ.get(CONTAINMENT_PROFILE_ENV)
        != CONTAINMENT_PROFILE_VERSION
    )


from .sandbox import _uv_dependency_context


def _acceptable_candidate_filesystems(
    containment: dict[str, object],
) -> tuple[str, ...]:
    """read-only always; the inherited marker only inside matching nesting.

    A receipt produced under inherited containment (nested verification —
    the outer supervisor-tree profile was the enforced boundary) records
    that honestly. It validates only while the validator itself runs
    inside the same containment; at the top level "read-only" remains the
    sole acceptable claim.
    """
    if containment.get("provider") == MACHINE_CELL_PROVIDER:
        return ("identity-checked",)
    if (containment.get("inherited") is True
            and os.environ.get(CONTAINMENT_MARKER_ENV) == "1"
            and os.environ.get(CONTAINMENT_PROFILE_ENV)
            == CONTAINMENT_PROFILE_VERSION):
        return ("read-only", "inherited-outer-write-containment")
    return ("read-only",)


def _containment_provider() -> tuple[str, bool]:
    """Select an OS boundary without weakening any host's default.

    Darwin always uses Seatbelt. Linux can name a disposable machine cell as
    the boundary only through the exact opt-in value; all other hosts and
    values remain unavailable.
    """
    if sys.platform == "darwin":
        return "seatbelt", Path(SANDBOX_EXEC).is_file()
    if (sys.platform == "linux"
            and os.environ.get(VERIFICATION_CONTAINMENT_ENV)
            == MACHINE_CELL_PROVIDER):
        return MACHINE_CELL_PROVIDER, True
    return "unavailable", False


def _sbpl_string(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


class ProfileCompilationError(RuntimeError):
    pass


def _destination_host_port(destination: str) -> tuple[str, str]:
    value = destination.strip()
    if value.startswith("["):
        close = value.find("]")
        if close > 0:
            suffix = value[close + 1:]
            if not suffix:
                return value[1:close], "*"
            if (suffix.startswith(":")
                    and (suffix[1:].isdigit() or suffix[1:] == "*")):
                return value[1:close], suffix[1:]
        raise ProfileCompilationError(f"invalid bracketed destination: {value}")
    try:
        ipaddress.ip_address(value)
        return value, "*"
    except ValueError:
        pass
    host, separator, port = value.rpartition(":")
    if separator and host and (port.isdigit() or port == "*"):
        return host, port
    return value, "*"


def _seatbelt_ip_target(destination: str) -> str:
    host, port = _destination_host_port(destination)
    if host.lower() == "localhost":
        return f"localhost:{port}"
    try:
        address = ipaddress.ip_address(host)
    except ValueError as exc:
        raise ProfileCompilationError(
            f"hostname destination cannot be compiled: {destination}") from exc
    rendered = f"[{address.compressed}]" if address.version == 6 else address.compressed
    return f"{rendered}:{port}"


_LOOPBACK_RULES = tuple(f'(allow network-{kind} ({side} ip "localhost:*"))' for kind, side
                        in (("bind", "local"), ("inbound", "local"), ("outbound", "remote")))


def _loopback_rules(network: bool, destinations) -> tuple[str, ...]:
    # Unrequested network keeps every loopback rule; a declared loopback
    # destination keeps bind and inbound; otherwise the cell has no loopback.
    return (_LOOPBACK_RULES if not network else _LOOPBACK_RULES[:2] if any(
        _loopback_target(_seatbelt_ip_target(item)) for item in destinations) else ())


def _loopback_target(target: str) -> bool:
    host, _ = _destination_host_port(target)
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


_REMOTE_IP_RULE = re.compile(
    r'^\(allow network-outbound \(remote ip "([^"\\]+)"\)\)$')
_LITERAL_IP_RULE = re.compile(
    r'^\(allow network-outbound \(require-all \(remote ip "\*:([^"\\]+)"\) '
    r'\(literal "([^"\\]+)"\)\)\)$')
_REGEX_IP_RULE = re.compile(
    r'^\(allow network-outbound \(require-all \(remote ip "\*:\*"\) '
    r'\(regex #"\^(.+):\[0-9\]\+\$"\)\)\)$')


def _seatbelt_network_rule(destination: str) -> str:
    """Use Seatbelt's real grammar: ``remote ip`` scopes family/port and a
    required literal/regex scopes the numeric address. Its host token accepts
    only ``*`` or ``localhost``; putting an arbitrary hostname or numeric IP
    there is the compile failure that caused the v2 rollback.
    """
    target = _seatbelt_ip_target(destination)
    host, port = _destination_host_port(target)
    if host.lower() == "localhost":
        return ("(allow network-outbound (remote ip "
                f"{_sbpl_string(target)}))")
    if port != "*":
        return ("(allow network-outbound (require-all "
                f"(remote ip {_sbpl_string('*:' + port)}) "
                f"(literal {_sbpl_string(target)})))")
    escaped_host = re.escape(
        f"[{host}]" if ipaddress.ip_address(host).version == 6 else host)
    return ("(allow network-outbound (require-all (remote ip \"*:*\") "
            f"(regex #\"^{escaped_host}:[0-9]+$\")))")


def _compile_seatbelt_profile(profile: str) -> None:
    """Pure, fail-closed parser seam for every profile shape we emit."""
    depth = 0
    quoted = False
    escaped = False
    for character in profile:
        if quoted:
            if escaped:
                escaped = False
            elif character == "\\":
                escaped = True
            elif character == '"':
                quoted = False
            continue
        if character == '"':
            quoted = True
        elif character == "(":
            depth += 1
        elif character == ")":
            depth -= 1
            if depth < 0:
                raise ProfileCompilationError("unbalanced closing parenthesis")
    if quoted or depth:
        raise ProfileCompilationError("unterminated string or expression")
    if not profile.startswith("(version 1)\n") or '(import "system.sb")\n' not in profile:
        raise ProfileCompilationError("missing required Seatbelt prologue")
    for line in profile.splitlines():
        if "(remote ip " not in line:
            continue
        text = line.strip()
        direct = _REMOTE_IP_RULE.fullmatch(text)
        literal = _LITERAL_IP_RULE.fullmatch(text)
        regex = _REGEX_IP_RULE.fullmatch(text)
        if direct is not None:
            host, port = _destination_host_port(direct.group(1))
            if host.lower() != "localhost" or (
                    port != "*" and not port.isdigit()):
                raise ProfileCompilationError("invalid direct remote-ip rule")
        elif literal is not None:
            remote_port, target = literal.groups()
            host, port = _destination_host_port(target)
            try:
                ipaddress.ip_address(host)
            except ValueError as exc:
                raise ProfileCompilationError("literal network rule lacks IP") from exc
            if port != remote_port:
                raise ProfileCompilationError("network rule port mismatch")
        elif regex is not None:
            # The generator supplies this only for a parsed literal IP with an
            # all-ports grant. Reject hostname-shaped patterns defensively.
            pattern = regex.group(1).replace("\\", "")
            host = pattern[1:-1] if pattern.startswith("[") else pattern
            try:
                ipaddress.ip_address(host)
            except ValueError as exc:
                raise ProfileCompilationError("regex network rule lacks IP") from exc
        else:
            raise ProfileCompilationError("invalid remote-ip rule")


_LIBSANDBOX = "/usr/lib/libsandbox.1.dylib"
# Representative shapes the production profile builder can emit, keyed by
# the (network, destinations) arguments _containment_profile takes. Kept in
# one place so the compilation probe below and its tests describe the same
# matrix production verification actually runs under.
SEATBELT_PROFILE_MATRIX_CASES: tuple[
    tuple[str, bool, list[str] | None], ...,
] = (
    ("outbound-network-denied", False, None),
    ("loopback-only", True, ["127.0.0.1:8443"]),
    ("destination-list", True, ["198.51.100.7:443", "[2001:db8::7]:443"]),
)
SEATBELT_PROFILE_MATRIX_LABELS = [
    label for label, _network, _destinations in SEATBELT_PROFILE_MATRIX_CASES
]


@lru_cache(maxsize=1)
def _libsandbox_compiler() -> ctypes.CDLL | None:
    """Bind the private libsandbox compile-only entry points once.

    Disassembling ``/usr/bin/sandbox-exec`` (its ``-p``/``-f`` handling)
    shows the exact call chain the system's own compiler front end uses:
    ``sandbox_create_params`` -> ``sandbox_compile_string`` ->
    ``sandbox_free_profile``/``_params``/``_error``. None of it touches
    ``sandbox_apply``, so binding it validates SBPL with the real compiler
    while staying nested-safe: it needs no privilege ``sandbox_apply``
    itself requires, so it still works from inside an already-applied outer
    verification profile (where a nested ``sandbox-exec -f ... `` apply
    fails outright with ``sandbox_apply: Operation not permitted``).
    """
    if sys.platform != "darwin":
        return None
    try:
        library = ctypes.CDLL(_LIBSANDBOX)
        library.sandbox_create_params.restype = ctypes.c_void_p
        library.sandbox_create_params.argtypes = []
        library.sandbox_compile_string.restype = ctypes.c_void_p
        library.sandbox_compile_string.argtypes = [
            ctypes.c_char_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_char_p),
        ]
        library.sandbox_free_profile.restype = None
        library.sandbox_free_profile.argtypes = [ctypes.c_void_p]
        library.sandbox_free_params.restype = None
        library.sandbox_free_params.argtypes = [ctypes.c_void_p]
        library.sandbox_free_error.restype = None
        library.sandbox_free_error.argtypes = [ctypes.c_char_p]
    except (OSError, AttributeError):
        return None
    return library


def _host_seatbelt_compile_error(profile: str) -> str | None:
    """``None`` when the REAL host Seatbelt compiler accepts ``profile``,
    else its diagnostic text. Only compiles: never calls ``sandbox_apply``,
    never execs anything, so no candidate or test payload is launched and no
    profile is applied. Fails closed (returns a diagnostic rather than
    silently passing) when the compiler itself is unreachable, matching
    every other containment-unavailable path in this module.
    """
    library = _libsandbox_compiler()
    if library is None:
        return "host Seatbelt compiler unavailable on this platform"
    params = library.sandbox_create_params()
    if not params:
        return "host Seatbelt compiler could not allocate parameters"
    try:
        error = ctypes.c_char_p()
        compiled = library.sandbox_compile_string(
            profile.encode("utf-8"), params, ctypes.byref(error))
        try:
            if compiled:
                return None
            return (error.value or b"unknown compile error").decode(
                "utf-8", "replace")
        finally:
            if compiled:
                library.sandbox_free_profile(compiled)
            if error.value:
                library.sandbox_free_error(error)
    finally:
        library.sandbox_free_params(params)


def _require_host_seatbelt_compile(profile: str, *, label: str) -> None:
    """Raise :class:`ProfileCompilationError` naming ``label`` and the real
    host compiler's own diagnostic when it rejects ``profile``."""
    error = _host_seatbelt_compile_error(profile)
    if error is not None:
        raise ProfileCompilationError(
            f"host Seatbelt compiler rejected the {label}: {error}"
        )


def _seatbelt_profile_matrix(worktree: Path, scratch: Path) -> dict[str, str]:
    """Build the representative profile matrix with the SAME production
    builder (:func:`_containment_profile`) verification itself uses, so the
    compilation probe validates exactly what a real run could emit — not a
    hand-authored stand-in shape."""
    matrix: dict[str, str] = {}
    for label, network, destinations in SEATBELT_PROFILE_MATRIX_CASES:
        profile, _ = _containment_profile(
            worktree=worktree, scratch=scratch, network=network,
            destinations=destinations,
        )
        matrix[label] = profile
    return matrix


def _validate_seatbelt_profile_matrix(worktree: Path, scratch: Path) -> None:
    """Fail-closed pre-flight: every representative profile shape the
    production builders can emit must compile under the real host Seatbelt
    compiler before any lane command starts. Raises
    :class:`ProfileCompilationError` naming the failing matrix case and the
    compiler's own diagnostic — actionable evidence, not a bare failure.
    """
    for label, profile in _seatbelt_profile_matrix(worktree, scratch).items():
        _require_host_seatbelt_compile(profile, label=f"{label!r} matrix profile")


_DENIED_DESTINATION_PATTERNS = (
    re.compile(rb"[Cc]ould not resolve host:?\s*([A-Za-z0-9.:\-\[\]]+)"),
    re.compile(rb"[Ff]ailed to connect to ([A-Za-z0-9.:\-\[\]]+) port (\d+)"),
    re.compile(rb"dial tcp:? .*?([A-Za-z0-9.:\-\[\]]+):(\d+)"),
    re.compile(rb"[Nn]etwork is unreachable.*?([A-Za-z0-9.:\-\[\]]+)"),
)


def _extract_denied_destination(stdout: bytes, stderr: bytes) -> str | None:
    blob = stdout + b"\n" + stderr
    for pattern in _DENIED_DESTINATION_PATTERNS:
        match = pattern.search(blob)
        if match:
            groups = [group for group in match.groups() if group]
            if groups:
                host = groups[0].decode("utf-8", "replace")
                if len(groups) == 1:
                    return host
                port = groups[1].decode()
                rendered = (f"[{host}]:{port}"
                            if ":" in host and not host.startswith("[")
                            else f"{host}:{port}")
                return rendered
    return None


def _resolved_existing(paths: tuple[Path | str, ...]) -> list[str]:
    seen: dict[str, None] = {}
    for item in paths:
        path = Path(item)
        if path.exists():
            seen.setdefault(path.resolve().as_posix(), None)
    return list(seen)


def _minimal_roots(paths: list[str]) -> list[str]:
    """Drop roots already covered by a broader root."""
    selected: list[str] = []
    for path in sorted(paths, key=lambda item: (len(Path(item).parts), item)):
        if any(path == root or path.startswith(root.rstrip("/") + "/")
               for root in selected):
            continue
        selected.append(path)
    return selected


def _git_read_roots(worktree: Path) -> tuple[Path, ...]:
    """Resolve only the linked checkout's Git directories without invoking Git."""
    dot_git = worktree / ".git"
    if dot_git.is_dir():
        git_dir = dot_git.resolve()
    else:
        try:
            marker = dot_git.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeError):
            return ()
        if not marker.startswith("gitdir: "):
            return ()
        git_dir = Path(marker[8:])
        if not git_dir.is_absolute():
            git_dir = dot_git.parent / git_dir
        git_dir = git_dir.resolve()
    roots = [git_dir]
    try:
        common = (git_dir / "commondir").read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        common = ""
    if common:
        common_dir = Path(common)
        if not common_dir.is_absolute():
            common_dir = git_dir / common_dir
        roots.append(common_dir.resolve())
    return tuple(roots)


def _git_immutable_roots(worktree: Path) -> list[str]:
    """Return the marker plus every Git directory resolved from its old bytes."""
    # Canonicalize the parent (not the final marker): Seatbelt evaluates the
    # macOS `/var` alias as `/private/var`, while resolving the final component
    # would lose the identity of a malicious `.git` symlink.
    dot_git = worktree.resolve() / ".git"
    roots: list[str] = []
    try:
        dot_git.lstat()
    except FileNotFoundError:
        pass
    else:
        roots.append(dot_git.as_posix())
    roots.extend(_resolved_existing(_git_read_roots(worktree)))
    return list(dict.fromkeys(roots))


def _hash_json(value: object) -> str:
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


def _git_reference_state(
    worktree: Path, *, tracked_ref_names: tuple[str, ...] = (),
) -> dict[str, object]:
    """Resolve exactly the refs a candidate run can itself move.

    Reads only Git plumbing (``rev-parse``, ``symbolic-ref``, ``show-ref``):
    ref VALUES, never raw ``.git`` bytes, inodes, mtimes, or directory
    listings. A plain ``git commit`` + ``git reset`` sequence leaves dangling
    loose objects and admin-file churn (``ORIG_HEAD``, reflogs,
    ``COMMIT_EDITMSG``) behind, but none of that moves a ref's value, so none
    of it moves this identity.

    Deliberately narrow on WHICH refs: the shared Git common dir also holds
    ``origin/*`` and sibling ``agentos/*`` branches for other worktrees. A
    prior version bound every ref ``show-ref`` reported, so unrelated
    ref churn elsewhere in the shared checkout (another candidate landing,
    a fetch of ``origin/main``) false-positive-refused an otherwise green
    result. Only refs this candidate run can actually move are bound here:
    HEAD's resolved commit, the branch name HEAD currently follows (moving
    that branch necessarily moves HEAD's resolution too, so this also
    catches a retarget of the candidate's own branch), and any ref name the
    caller explicitly names via ``tracked_ref_names``.
    """
    root = worktree.resolve(strict=True)
    command = [*_git_argv(root), f"--work-tree={root.as_posix()}"]
    env = _trusted_git_env()
    head = subprocess.run(
        [*command, "rev-parse", "--verify", "HEAD^{commit}"],
        cwd=root, env=env, capture_output=True, check=False,
    )
    if head.returncode:
        raise OSError(
            "cannot resolve candidate HEAD: "
            + head.stderr.decode("utf-8", errors="replace")[:300]
        )
    resolved_head = head.stdout.decode("ascii", errors="replace").strip()
    symbolic = subprocess.run(
        [*command, "symbolic-ref", "-q", "HEAD"],
        cwd=root, env=env, capture_output=True, check=False,
    )
    branch_ref = (
        symbolic.stdout.decode("utf-8", errors="replace").strip()
        if symbolic.returncode == 0 else ""
    )
    wanted = dict.fromkeys((
        *((branch_ref,) if branch_ref else ()), *tracked_ref_names,
    ))
    ref_values: dict[str, str | None] = {name: None for name in wanted}
    if wanted:
        refs = subprocess.run(
            [*command, "show-ref"],
            cwd=root, env=env, capture_output=True, check=False,
        )
        if refs.returncode not in (0, 1):
            raise OSError(
                "cannot enumerate candidate refs: "
                + refs.stderr.decode("utf-8", errors="replace")[:300]
            )
        for line in refs.stdout.decode("utf-8", errors="replace").splitlines():
            if not line:
                continue
            value, _, name = line.partition(" ")
            if name in ref_values:
                ref_values[name] = value
    return {"head": resolved_head, "branch": branch_ref, "refs": ref_values}


def _git_reference_identity(
    worktree: Path, *, tracked_ref_names: tuple[str, ...] = (),
) -> str:
    """Bind the exact ref state ``_git_reference_state`` resolves to a hash."""
    return _hash_json(
        _git_reference_state(worktree, tracked_ref_names=tracked_ref_names)
    )


def _describe_git_reference_change(
    before: dict[str, object], after: dict[str, object],
) -> str:
    """Name exactly which bound ref(s) moved, with before/after values."""
    changes: list[str] = []
    if before.get("head") != after.get("head"):
        changes.append(f"HEAD {before.get('head')} -> {after.get('head')}")
    if before.get("branch") != after.get("branch"):
        changes.append(
            "HEAD branch "
            f"{before.get('branch') or '(detached)'} -> "
            f"{after.get('branch') or '(detached)'}"
        )
    before_refs = before.get("refs") or {}
    after_refs = after.get("refs") or {}
    for name in sorted({*before_refs, *after_refs}):
        old, new = before_refs.get(name), after_refs.get(name)
        if old != new:
            changes.append(
                f"{name} {old or '(missing)'} -> {new or '(missing)'}"
            )
    if not changes:
        return "candidate git reference identity changed"
    return "candidate git reference changed: " + "; ".join(changes)


def _git_metadata_inodes(worktree: Path) -> set[tuple[int, int]]:
    """Collect (device, inode) of every regular file under the candidate's
    Git metadata roots, without reading file bytes."""
    marker = worktree.resolve() / ".git"
    roots = [marker, *_git_read_roots(worktree)]
    distinct: list[Path] = []
    for root in roots:
        if not any(root == seen for seen in distinct):
            distinct.append(root)
    protected: set[tuple[int, int]] = set()

    def visit(path: Path) -> None:
        metadata = path.lstat()
        if stat.S_ISREG(metadata.st_mode):
            protected.add((metadata.st_dev, metadata.st_ino))
        elif stat.S_ISDIR(metadata.st_mode):
            for child in path.iterdir():
                visit(child)

    for root in distinct:
        try:
            root.lstat()
        except FileNotFoundError:
            continue
        visit(root)
    return protected


def _reject_git_metadata_hardlink_aliases(
    worktree: Path, *, writable_roots: tuple[Path, ...] = (),
) -> None:
    """Refuse a hard-link alias of Git metadata reachable from a writable root.

    A fresh point-in-time scan only: it never compares its result against a
    prior observation, so unrelated Git-directory churn between calls cannot
    make it false-positive.
    """
    protected = _git_metadata_inodes(worktree)
    if not protected:
        return
    immutable = _git_immutable_roots(worktree)
    for writable in writable_roots:
        if not writable.exists():
            continue

        def fail_walk(error: OSError) -> None:
            raise error

        for directory, names, files in os.walk(
            writable, followlinks=False, onerror=fail_walk,
        ):
            here = Path(directory)
            names[:] = [
                name for name in names
                if not any(
                    (here / name).absolute() == Path(root)
                    or (here / name).absolute().is_relative_to(Path(root))
                    for root in immutable
                )
            ]
            for name in files:
                alias = here / name
                if any(
                    alias.absolute() == Path(root)
                    or alias.absolute().is_relative_to(Path(root))
                    for root in immutable
                ):
                    continue
                metadata = alias.lstat()
                if (stat.S_ISREG(metadata.st_mode)
                        and (metadata.st_dev, metadata.st_ino) in protected):
                    raise OSError(
                        "Git metadata has a hard-link alias in a writable root: "
                        f"{alias}"
                    )


def _is_tolerated_ignored_bytecode(path: str) -> bool:
    """True only for ignored Python bytecode entries in worktree status.

    Git reports ignored content either as a collapsed ``__pycache__/``
    directory entry or as individual ``*.pyc``/``*.pyo`` paths. Only those
    entries are non-invalidating: the contained child can never import them
    (cache reads are redirected to scratch by ``PYTHONPYCACHEPREFIX`` and
    bytecode writes stay disabled), and hard-link aliases beneath them remain
    rejected by ``_reject_worktree_hardlink_aliases``.
    """
    parsed = PurePosixPath(path)
    if (not parsed.name or parsed.is_absolute() or ".." in parsed.parts):
        return False
    if path.endswith("/"):
        return parsed.name == "__pycache__"
    return parsed.suffix in (".pyc", ".pyo")


# Field count preceding the path in each `git status --porcelain=v2 -z`
# record tag, per git-status(1): ordinary changed, rename/copy, and unmerged
# entries carry a fixed number of metadata fields before the path.
_STATUS_RECORD_PATH_OFFSET = {b"1": 7, b"2": 8, b"u": 9}


def _classify_status_record(record: bytes) -> tuple[str, str] | None:
    """Classify one `git status --porcelain=v2 -z` record.

    Returns ``(classification, relative_path)`` where classification is
    ``"tracked"`` (modified/renamed/unmerged index entry), ``"untracked"``,
    or ``"ignored"``. Returns ``None`` for a record this function does not
    recognize, including the bare orig-path continuation record `-z` emits
    after a rename/copy entry (already surfaced via its paired ``2`` record).
    """
    tag, _, rest = record.partition(b" ")
    if tag in (b"?", b"!"):
        return ("untracked" if tag == b"?" else "ignored"), os.fsdecode(rest)
    offset = _STATUS_RECORD_PATH_OFFSET.get(tag)
    if offset is None:
        return None
    fields = rest.split(b" ")
    if len(fields) <= offset:
        return None
    return "tracked", os.fsdecode(b" ".join(fields[offset:]))


# Short FIXED allowlist of tool-cache directory names swept from a candidate
# worktree after the executor exits and before identity binding. These
# droppings carry no candidate content, so the exact-HEAD binding must not
# dead-end on them; every other stray byte stays fatal. No policy key, no
# env override: nothing beyond this list is ever swept.
TOOL_CACHE_SWEEP_DIRS = (
    ".mypy_cache", ".pytest_cache", ".ruff_cache", "__pycache__",
    # Package-manager installs an executor ran inside its worktree. Verification
    # prepares its own dependency copy; an untracked install is never delivered.
    "node_modules",
)

# Short FIXED allowlist of documented generated-artifact paths swept the same
# way, but matched by exact relative path rather than bare name: unlike the
# tool caches above, ``.build`` is too generic a name to sweep wherever it
# appears, so these are pinned to the exact locations
# ``apps/ios/.gitignore`` documents as xcodegen/xcodebuild output.
GENERATED_ARTIFACT_SWEEP_PATHS = (
    "apps/ios/AgentOS.xcodeproj", "apps/ios/.build",
)

# Short FIXED allowlist of build-output directory names an executor leaves
# when it runs a repository's own build or preview while checking its work.
# These names are generic, so unlike TOOL_CACHE_SWEEP_DIRS they are swept only
# when the candidate repository itself declares them ignored (git check-ignore)
# and nothing beneath them is tracked. Verification builds in its own copy.
IGNORED_BUILD_OUTPUT_SWEEP_DIRS = (
    "dist", "dist-preview", "build", ".next", ".turbo", ".vite", "coverage",
)


def _sweep_name_allowed(root: Path, name: str, relative: str) -> bool:
    """A tool cache anywhere, or a build-output name the candidate ignores."""
    if name in TOOL_CACHE_SWEEP_DIRS:
        return True
    return name in IGNORED_BUILD_OUTPUT_SWEEP_DIRS and _declared_ignored(root, relative)


def _declared_ignored(root: Path, relative: str) -> bool:
    """True only when the candidate's own ignore rules match ``relative``."""
    checked = subprocess.run(
        [*_git_argv(root), "check-ignore", "-q", "--no-index", relative + "/"],
        cwd=root, env=_trusted_git_env(), capture_output=True, check=False,
    )
    return checked.returncode == 0


def sweep_tool_cache_droppings(worktree: Path) -> list[str]:
    """Remove known tool-cache and generated-artifact droppings from a
    candidate worktree.

    Only directories named in ``TOOL_CACHE_SWEEP_DIRS`` (matched anywhere by
    name) or listed in ``GENERATED_ARTIFACT_SWEEP_PATHS`` (matched by exact
    relative path) are removed, only when nothing beneath them is tracked,
    and never through a symlink. Fails closed: when the tracked inventory
    cannot be enumerated, nothing is removed. Returns the sorted relative
    paths actually removed so the caller receipts the sweep; a clean
    worktree returns an empty list.
    """
    root = worktree.resolve(strict=True)
    listing = subprocess.run(
        [*_git_argv(root), "ls-files", "-z"],
        cwd=root, env=_trusted_git_env(), capture_output=True, check=False,
    )
    if listing.returncode:
        raise OSError(
            "cannot enumerate tracked candidate files for tool-cache sweep: "
            + listing.stderr.decode("utf-8", errors="replace")[:300]
        )
    tracked = [os.fsdecode(raw) for raw in listing.stdout.split(b"\0") if raw]

    def sweepable(path: Path, relative: str) -> bool:
        return not (
            path.is_symlink() or any(
                entry == relative or entry.startswith(relative + "/")
                for entry in tracked)
        )

    removed: list[str] = []
    for directory, names, _files in os.walk(root, topdown=True,
                                            followlinks=False):
        names.sort()
        here = Path(directory)
        for name in tuple(names):
            if name == ".git":
                names.remove(name)
                continue
            path = here / name
            relative = path.relative_to(root).as_posix()
            if not _sweep_name_allowed(root, name, relative):
                continue
            if not sweepable(path, relative):
                continue
            shutil.rmtree(path)
            names.remove(name)
            removed.append(relative)
    for relative in GENERATED_ARTIFACT_SWEEP_PATHS:
        path = root / relative
        try:
            is_dir = path.is_dir()
        except OSError:
            continue
        if not is_dir or not sweepable(path, relative):
            continue
        shutil.rmtree(path)
        removed.append(relative)
    return sorted(removed)


def _tracked_worktree_identity(worktree: Path, expected_head: str) -> str:
    """Bind the requested commit to the exact tracked bytes verification reads."""
    root = worktree.resolve(strict=True)
    command = [*_git_argv(root), f"--work-tree={root.as_posix()}"]
    top = subprocess.run([*command, "rev-parse", "--show-toplevel"],
                         cwd=root, env=_trusted_git_env(), capture_output=True,
                         check=False)
    observed_top = Path(
        top.stdout.decode("utf-8", errors="replace").strip()
    ).resolve() if top.stdout.strip() else None
    if top.returncode or observed_top != root:
        raise OSError("candidate Git worktree route does not match its root")
    head = subprocess.run([*command, "rev-parse", "--verify", "HEAD^{commit}"],
                          cwd=root, env=_trusted_git_env(), capture_output=True,
                          check=False)
    observed_head = head.stdout.decode("ascii", errors="replace").strip()
    if head.returncode or observed_head != expected_head:
        raise OSError(
            "candidate HEAD does not match requested verification head "
            f"({observed_head or 'unavailable'} != {expected_head})"
        )
    listing = subprocess.run([*command, "ls-files", "--stage", "-z"],
                             cwd=root, env=_trusted_git_env(),
                             capture_output=True,
                             check=False)
    if listing.returncode:
        raise OSError(
            "cannot enumerate tracked candidate files: "
            + listing.stderr.decode("utf-8", errors="replace")[:300]
        )
    rows: list[dict[str, object]] = []
    for raw in listing.stdout.split(b"\0"):
        if not raw:
            continue
        try:
            prefix, path_bytes = raw.split(b"\t", 1)
            mode, object_id, stage = prefix.split(b" ", 2)
        except ValueError as exc:
            raise OSError("malformed tracked candidate entry") from exc
        relative = os.fsdecode(path_bytes)
        parsed = PurePosixPath(relative)
        if (stage != b"0" or not relative or parsed.is_absolute()
                or ".." in parsed.parts):
            raise OSError(f"unsafe tracked candidate entry: {relative!r}")
        path = worktree.joinpath(*parsed.parts)
        try:
            metadata = path.lstat()
        except OSError as exc:
            raise OSError(f"tracked candidate path unavailable: {relative}") from exc
        row: dict[str, object] = {
            "path": relative, "index_mode": os.fsdecode(mode),
            "index_object": os.fsdecode(object_id),
            "kind": stat.S_IFMT(metadata.st_mode),
            "mode": stat.S_IMODE(metadata.st_mode),
            "size": metadata.st_size,
        }
        if stat.S_ISREG(metadata.st_mode):
            if mode not in (b"100644", b"100755"):
                raise OSError(f"tracked candidate mode mismatch: {relative}")
            if metadata.st_nlink != 1:
                raise OSError(
                    f"tracked candidate has a hard-link alias: {relative}"
                )
            data = path.read_bytes()
            algorithm = "sha1" if len(object_id) == 40 else "sha256"
            blob = f"blob {len(data)}\0".encode() + data
            if hashlib.new(algorithm, blob).hexdigest().encode() != object_id:
                raise OSError(f"tracked candidate bytes differ from HEAD: {relative}")
            if (mode == b"100755") != bool(metadata.st_mode & stat.S_IXUSR):
                raise OSError(f"tracked candidate executable mode differs: {relative}")
            row["sha256"] = hashlib.sha256(data).hexdigest()
        elif stat.S_ISLNK(metadata.st_mode):
            if mode != b"120000":
                raise OSError(f"tracked candidate mode mismatch: {relative}")
            target = os.fsencode(os.readlink(path))
            algorithm = "sha1" if len(object_id) == 40 else "sha256"
            blob = f"blob {len(target)}\0".encode() + target
            if hashlib.new(algorithm, blob).hexdigest().encode() != object_id:
                raise OSError(f"tracked candidate symlink differs: {relative}")
            row["target"] = os.fsdecode(target)
        elif stat.S_ISDIR(metadata.st_mode) and mode == b"160000":
            row["submodule_identity"] = _tracked_worktree_identity(
                path, os.fsdecode(object_id))
        elif not stat.S_ISDIR(metadata.st_mode):
            raise OSError(f"unsupported tracked candidate type: {relative}")
        else:
            raise OSError(f"tracked candidate directory mode mismatch: {relative}")
        rows.append(row)
    status = subprocess.run(
        [
            *command, "status", "--porcelain=v2", "-z",
            "--untracked-files=all", "--ignored=matching",
        ],
        cwd=worktree, env=_trusted_git_env(), capture_output=True,
        check=False,
    )
    if status.returncode:
        raise OSError(
            "cannot inspect complete candidate worktree status: "
            + status.stderr.decode("utf-8", errors="replace")[:300]
        )
    for record in status.stdout.split(b"\0"):
        if not record:
            continue
        classified = _classify_status_record(record)
        if classified is None:
            continue
        classification, relative = classified
        if classification == "ignored" and _is_tolerated_ignored_bytecode(
                relative):
            continue
        raise OSError(
            f"candidate worktree has {classification} content outside "
            f"exact HEAD: {relative}"
        )
    encoded = json.dumps(rows, sort_keys=True, separators=(",", ":")).encode()
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


def _reject_worktree_hardlink_aliases(worktree: Path) -> None:
    """Reject every regular-file hardlink reachable through the candidate tree.

    Git's tracked-file inventory deliberately omits ignored files.  Seatbelt is
    path based, so an ignored hardlink created during execution could otherwise
    make an ambient host file readable through an allowed worktree path.  Walk
    without following directory symlinks and inspect the complete candidate
    namespace, including ignored and untracked entries.
    """
    for directory, names, files in os.walk(worktree, followlinks=False):
        names.sort()
        files.sort()
        here = Path(directory)
        for name in (*names, *files):
            path = here / name
            try:
                metadata = path.lstat()
            except OSError as exc:
                raise OSError(
                    f"candidate path unavailable during hard-link scan: {path}"
                ) from exc
            if stat.S_ISREG(metadata.st_mode) and metadata.st_nlink != 1:
                relative = path.relative_to(worktree)
                raise OSError(
                    "candidate worktree has a hard-link alias: "
                    f"{relative.as_posix()}"
                )


def _executable_identity(executable: str) -> dict[str, object]:
    """Bind a launch policy to the exact wrapper/target bytes and file identity."""
    identity = _stable_file_identity(Path(executable))
    return {
        **identity,
        "sha256": str(identity["sha256"]).removeprefix("sha256:"),
    }


def _policy_digest(policy: dict[str, object]) -> str:
    encoded = json.dumps(policy, sort_keys=True, separators=(",", ":")).encode()
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


#: A file whose ctime is this recent is read twice without the cache (see
#: _walked_file_digest). Linux stamps ctime from a coarse clock, so a same-size
#: rewrite inside one tick keeps every field of the cache key; git calls
#: such entries "racily clean".
RACY_CTIME_NS = 2_000_000_000


@lru_cache(maxsize=100_000)
def _cached_file_digest(
    name: str, device: int, inode: int, mode: int, size: int,
    mtime_ns: int, ctime_ns: int,
) -> str:
    """Reuse bytes only while the filesystem's non-forgeable identity agrees."""
    return _file_digest(name, device, inode, mode, size, mtime_ns, ctime_ns)


def _file_digest(
    name: str, device: int, inode: int, mode: int, size: int,
    mtime_ns: int, ctime_ns: int,
) -> str:
    """Hash one regular file; refuse it if its identity moves before or during the read."""
    resolved = Path(name)
    with resolved.open("rb") as handle:
        before = os.fstat(handle.fileno())
        if not stat.S_ISREG(before.st_mode):
            raise OSError(f"not a regular file: {resolved}")
        expected = (
            device, inode, mode, size, mtime_ns, ctime_ns,
        )
        observed = (
            before.st_dev, before.st_ino, before.st_mode, before.st_size,
            before.st_mtime_ns, before.st_ctime_ns,
        )
        if observed != expected:
            raise OSError(f"file changed before hashing: {resolved}")
        digest = hashlib.sha256()
        while chunk := handle.read(1024 * 1024):
            digest.update(chunk)
        after = os.fstat(handle.fileno())
    final = (
        after.st_dev, after.st_ino, after.st_mode, after.st_size,
        after.st_mtime_ns, after.st_ctime_ns,
    )
    if final != expected:
        raise OSError(f"file changed while hashing: {resolved}")
    return digest.hexdigest()


def _stable_file_identity(path: Path) -> dict[str, object]:
    """Hash one regular file while proving it did not move under the read."""
    resolved = path.resolve(strict=True)
    with resolved.open("rb") as handle:
        metadata = os.fstat(handle.fileno())
        if not stat.S_ISREG(metadata.st_mode):
            raise OSError(f"not a regular file: {resolved}")
        expected = (
            metadata.st_dev, metadata.st_ino, metadata.st_mode,
            metadata.st_size, metadata.st_mtime_ns, metadata.st_ctime_ns,
        )
        digest = _cached_file_digest(
            resolved.as_posix(), *expected,
        )
        handle_after = os.fstat(handle.fileno())
        path_after = resolved.stat()
    if expected != (
            handle_after.st_dev, handle_after.st_ino, handle_after.st_mode,
            handle_after.st_size, handle_after.st_mtime_ns,
            handle_after.st_ctime_ns,
    ) or expected != (
            path_after.st_dev, path_after.st_ino, path_after.st_mode,
            path_after.st_size, path_after.st_mtime_ns, path_after.st_ctime_ns,
    ):
        raise OSError(f"file changed around cached identity: {resolved}")
    return {
        "path": resolved.as_posix(), "device": metadata.st_dev,
        "inode": metadata.st_ino, "mode": stat.S_IMODE(metadata.st_mode),
        "size": metadata.st_size, "sha256": "sha256:" + digest,
    }


def _directory_binding(metadata: os.stat_result) -> tuple[int, int, int, int]:
    """What binds one directory across two observations of it.

    Its inode number is left out. On the core the root file system is an
    overlay over two block devices, where directory inode numbers do not
    persist: the kernel gives a directory a new number after it drops the old
    one from its cache. Measured 2026-11-11: 104 of the 457 directories under
    /usr/local were renumbered within three minutes while no file, mtime or
    ctime changed, and about 4% of merge gates since 11-09 failed with
    "verification runtime changed during execution: dependencies (/usr/local)".

    A changed or replaced directory still differs. Adding, removing or
    renaming an entry moves its mtime and ctime, a chmod moves its mode and
    ctime, and a directory renamed into its place carries its own ctime,
    which no caller can set. File rows keep their content digests.
    """
    return (metadata.st_dev, stat.S_IMODE(metadata.st_mode),
            metadata.st_mtime_ns, metadata.st_ctime_ns)


def _walked_file_digest(path: Path, metadata: os.stat_result) -> str:
    """Hash a regular file the tree walk observed, refusing a change mid-read.

    The walk has already resolved the root and observed this file, so its stat
    keys the content cache. A recent ctime may not move on a rewrite
    (RACY_CTIME_NS), so such a file skips the cache, which it would only
    churn, and is read twice.
    """
    expected = (metadata.st_dev, metadata.st_ino, metadata.st_mode,
                metadata.st_size, metadata.st_mtime_ns, metadata.st_ctime_ns)
    racy = metadata.st_ctime_ns >= time.time_ns() - RACY_CTIME_NS
    digest = (_file_digest if racy else _cached_file_digest)(path.as_posix(), *expected)
    after = path.lstat()
    if expected != (after.st_dev, after.st_ino, after.st_mode, after.st_size, after.st_mtime_ns,
                    after.st_ctime_ns) or (racy and digest != _file_digest(path.as_posix(), *expected)):
        raise OSError(f"file changed while hashing: {path}")
    return digest


def _tree_identity(root: Path) -> dict[str, object]:
    """Content-bind an exposed dependency tree, including symlink targets."""
    resolved = root.resolve(strict=True)
    rows: list[dict[str, object]] = []
    prefix_length = len(resolved.as_posix().rstrip("/")) + 1
    directories: dict[str, tuple[int, int, int, int]] = {}
    for directory, names, files in os.walk(resolved, followlinks=False):
        here = Path(directory)
        directories[here.as_posix()] = _directory_binding(here.stat())
        names.sort()
        files.sort()
        for name in [*names, *files]:
            path = here / name
            relative = path.as_posix()[prefix_length:]
            metadata = path.lstat()
            if stat.S_ISLNK(metadata.st_mode):
                rows.append({"path": relative, "kind": "symlink",
                             "target": os.readlink(path)})
            elif stat.S_ISREG(metadata.st_mode):
                digest = _walked_file_digest(path, metadata)
                rows.append({
                    "path": relative, "kind": "file",
                    "mode": stat.S_IMODE(metadata.st_mode), "size": metadata.st_size,
                    "sha256": "sha256:" + digest,
                })
            elif stat.S_ISDIR(metadata.st_mode):
                rows.append({
                    "path": relative, "kind": "directory",
                    "mode": stat.S_IMODE(metadata.st_mode),
                    "device": metadata.st_dev,
                    "mtime_ns": metadata.st_mtime_ns,
                    "ctime_ns": metadata.st_ctime_ns,
                })
            elif not stat.S_ISDIR(metadata.st_mode):
                rows.append({"path": relative, "kind": "other",
                             "mode": stat.S_IMODE(metadata.st_mode)})
    for name, expected in directories.items():
        if expected != _directory_binding(Path(name).stat()):
            raise OSError(f"dependency directory changed while hashing: {name}")
    root_identity = _path_metadata_identity(resolved)
    material = json.dumps(
        {"root": root_identity, "rows": rows},
        sort_keys=True, separators=(",", ":")).encode()
    return {
        "path": resolved.as_posix(), "entries": len(rows),
        "root": root_identity,
        "sha256": "sha256:" + hashlib.sha256(material).hexdigest(),
    }


#: Walks of one dependency tree before a change during hashing is final.
TREE_IDENTITY_ATTEMPTS = 3


def _dependency_identity(path: Path) -> dict[str, object]:
    """Content-bind either an exposed dependency file or directory tree.

    A tree's identity must come from one walk that saw nothing change. A
    concurrent writer can still touch it: on 2026-10-29 a Python process
    created a __pycache__ directory inside the core's Python library while a
    gate hashed it, and the check failed as environment_missing_tool. So a
    changed tree is walked again, a bounded number of times.
    """
    resolved = path.resolve(strict=True)
    if resolved.is_file():
        return _stable_file_identity(resolved)
    if resolved.is_dir():
        for attempt in range(TREE_IDENTITY_ATTEMPTS):
            try:
                return _tree_identity(resolved)
            except OSError as exc:
                if attempt + 1 == TREE_IDENTITY_ATTEMPTS or "changed while hashing" not in str(exc):
                    raise
    raise OSError(f"dependency is not a regular file or directory: {resolved}")


def _platform_identity() -> dict[str, str]:
    return {
        "system": platform.system(), "release": platform.release(),
        "machine": platform.machine(),
        "python": platform.python_version(),
        "implementation": sys.implementation.name,
    }


def _system_runtime_identity() -> dict[str, object]:
    """Bind the signed-system-volume identity exposed to verification."""
    version = Path("/System/Library/CoreServices/SystemVersion.plist")
    material: dict[str, object] = {"platform": _platform_identity()}
    if version.is_file():
        material["system_version"] = _stable_file_identity(version)
    return {**material, "digest": _policy_digest(material)}


def _selected_developer_directory() -> Path | None:
    selector = Path("/usr/bin/xcode-select")
    if selector.is_file():
        selected = subprocess.run(
            [selector.as_posix(), "-p"],
            env=_GIT_ENV, capture_output=True, text=True,
            check=False,
        )
        if selected.returncode == 0:
            developer = Path(selected.stdout.strip())
            if developer.is_dir():
                return developer.resolve()
    return None


def _otool_binary() -> str:
    """Bypass the shim only for the same selected developer executable."""
    if sys.platform != "darwin" or any(os.environ.get(key) for key in ("TOOLCHAINS", "SDKROOT")):
        return "/usr/bin/otool"
    selected = os.environ.get("DEVELOPER_DIR")
    developer = Path(selected) if selected else _selected_developer_directory()
    return _developer_otool(developer) or "/usr/bin/otool"


def _developer_otool(developer: Path | None) -> str | None:
    if developer is not None and developer.is_absolute():
        try:
            root = developer.resolve(strict=True)
            tool = (root / "usr/bin/otool").resolve(strict=True)
            if (tool.is_relative_to(root) and tool.is_file()
                    and os.access(tool, os.X_OK)):
                return tool.as_posix()
        except (OSError, RuntimeError):
            pass
    return None


def _child_path() -> str:
    # Never let selecting Xcode globally replace ordinary commands such as
    # python3 with Xcode-private shims whose runtime closure differs.
    return SAFE_ENV["PATH"]


def _mutable_runtime_roots() -> tuple[Path, ...]:
    return tuple(
        Path(root).resolve()
        for root in _MUTABLE_TOOL_ROOTS
        if Path(root).is_dir()
    )


def _mutable_runtime_target_roots() -> tuple[Path, ...]:
    """Resolve fixed-PATH executable links to their versioned formula roots.

    Seatbelt applies ``subpath`` rules after symlink traversal. Reading
    ``/opt/homebrew/bin/node`` therefore also needs the resolved Cellar root,
    including while a contained test constructs a nested verification
    receipt. Limit this closure to versioned formula roots reached by an
    executable in the two fixed mutable PATH directories.
    """
    cellars = tuple(
        Path(root).resolve()
        for root in ("/opt/homebrew/Cellar", "/usr/local/Cellar")
        if Path(root).is_dir()
    )
    roots: dict[Path, None] = {}
    for directory in _mutable_runtime_roots():
        for entry in directory.iterdir():
            try:
                resolved = entry.resolve(strict=True)
                metadata = resolved.stat()
            except OSError:
                continue
            if not stat.S_ISREG(metadata.st_mode) or not metadata.st_mode & 0o111:
                continue
            for cellar in cellars:
                try:
                    relative = resolved.relative_to(cellar)
                except ValueError:
                    continue
                if len(relative.parts) >= 3:
                    roots.setdefault(
                        cellar / relative.parts[0] / relative.parts[1], None,
                    )
                    # A PATH executable's dylib deps live in SIBLING formula
                    # roots reached through /opt/homebrew/opt symlinks (node
                    # links libllhttp from the llhttp formula). dyld resolves
                    # those links in-kernel, so the resolved dep root must be
                    # readable too or the binary dies only when run as a
                    # DESCENDANT (direct invocation gets deps from
                    # _loadable_runtime_resources; brew's 2026-07 node bump
                    # exposed the gap).
                    for dep in _linked_formula_roots(resolved, cellars):
                        roots.setdefault(dep, None)
                break
    return tuple(roots)


_LINKED_FORMULA_CACHE: dict[str, tuple[Path, ...]] = {}


def _linked_formula_roots(
    binary: Path, cellars: tuple[Path, ...],
) -> tuple[Path, ...]:
    """Versioned formula roots of the dylibs a Cellar binary links."""
    key = binary.as_posix()
    cached = _LINKED_FORMULA_CACHE.get(key)
    if cached is not None:
        return cached
    deps: dict[Path, None] = {}
    try:
        listed = subprocess.run(
            [_otool_binary(), "-L", key],
            capture_output=True, text=True,
        )
    except (OSError, subprocess.SubprocessError):
        listed = None
    for line in (listed.stdout.splitlines() if listed else ()):
        candidate = line.strip().split(" (compatibility", 1)[0].strip()
        if not candidate.startswith("/"):
            continue
        try:
            target = Path(candidate).resolve(strict=True)
        except OSError:
            continue
        for cellar in cellars:
            try:
                relative = target.relative_to(cellar)
            except ValueError:
                continue
            if len(relative.parts) >= 3:
                deps.setdefault(
                    cellar / relative.parts[0] / relative.parts[1], None,
                )
            break
    result = tuple(deps)
    _LINKED_FORMULA_CACHE[key] = result
    return result


def _mutable_tool_roots_identity() -> list[dict[str, object]]:
    """Content-bind mutable non-system PATH roots the child may read."""
    return [_tree_identity(root) for root in _mutable_runtime_roots()]


def _xcode_contents() -> Path | None:
    developer = _selected_developer_directory()
    if developer is None or developer.name != "Developer":
        return None
    contents = developer.parent
    return contents.resolve() if contents.name == "Contents" else None


def _uses_xcode(executable: str, argv: list[str]) -> bool:
    contents = _xcode_contents()
    resolved = Path(executable).resolve()
    if contents is not None and resolved.is_relative_to(contents):
        return True
    names = {"xcodebuild", "xcrun", "swift", "swiftc"}
    if resolved.name in names or any(Path(value).name in names for value in argv):
        return True
    if contents is not None and resolved.parent == Path("/usr/bin"):
        selected = subprocess.run(
            ["/usr/bin/xcrun", "--find", resolved.name],
            env={**_GIT_ENV, "DEVELOPER_DIR": (contents / "Developer").as_posix()},
            capture_output=True, text=True, check=False,
        )
        if selected.returncode == 0:
            tool = Path(selected.stdout.strip())
            return tool.exists() and tool.resolve().is_relative_to(contents)
    return False


def _verification_xcode_context(
    executable: str, argv: list[str],
) -> tuple[bool, tuple[Path, ...]]:
    """Expose the selected signed-Xcode closure to bounded descendants.

    Verification children receive ``DEVELOPER_DIR``, but repository code can
    intentionally launch a subprocess with a sealed environment. On a host
    whose global selection is Xcode.app, that descendant's ``/usr/bin/git``
    shim falls back to the selected Xcode closure. Bind and expose that
    read-only closure up front; write access remains limited to scratch.
    """
    contents = _xcode_contents()
    uses_xcode = _uses_xcode(executable, argv)
    if contents is None:
        return uses_xcode, ()
    return uses_xcode, (contents,)


def _selected_developer_tool(name: str) -> Path | None:
    contents = _xcode_contents()
    if contents is None:
        return None
    selected = subprocess.run(
        ["/usr/bin/xcrun", "--no-cache", "--find", name],
        env={**_GIT_ENV, "DEVELOPER_DIR": (contents / "Developer").as_posix()},
        capture_output=True, text=True, check=False,
    )
    if selected.returncode:
        return None
    tool = Path(selected.stdout.strip())
    if (not tool.is_file()
            or not tool.resolve().is_relative_to(contents)):
        return None
    return tool.resolve()


_XCODE_SEAL_CACHE: dict[tuple, tuple[str, str]] = {}


def _xcode_seal(application: Path, *, deep: bool) -> tuple[str, str]:
    """codesign inspect+verify for a bundle, memoized on bundle identity.

    Each call costs seconds of CPU (a --deep verify of Xcode.app is
    minutes under load). Verification runs it twice per run — before and
    after — and parallel gate shards multiplied that into a self-inflicted
    load storm that reddened the gate and killed two automerges
    (2026-07-31). The cache key is the bundle's own (device, inode, mode,
    size, mtime, ctime), so a bundle that changes on disk re-verifies:
    drift detection is preserved, the repeated cost is not.
    """
    stamp = application.stat()
    key = (
        application.as_posix(), deep, stamp.st_dev, stamp.st_ino,
        stamp.st_mode, stamp.st_size, stamp.st_mtime_ns, stamp.st_ctime_ns,
    )
    cached = _XCODE_SEAL_CACHE.get(key)
    if cached is not None:
        return cached
    details = subprocess.run(
        ["/usr/bin/codesign", "-d", "--verbose=4", application.as_posix()],
        capture_output=True, text=True, check=False,
    )
    if details.returncode:
        raise OSError(details.stderr.strip() or "cannot inspect Xcode signature")
    verified = subprocess.run(
        [
            "/usr/bin/codesign", "--verify",
            *(("--deep",) if deep else ()),
            "--strict",
            "--continue", application.as_posix(),
        ],
        capture_output=True, text=True, check=False,
    )
    result = (
        details.stderr.strip(),
        (verified.stdout + verified.stderr).strip()
        if verified.returncode else "",
    )
    if verified.returncode:
        # Failures are not cached: the diagnostic is re-derived so a
        # transient interrupted read never freezes into a permanent verdict.
        return _xcode_seal_failure(result[0], result[1], verified.returncode)
    _XCODE_SEAL_CACHE[key] = result
    return result


def _xcode_seal_failure(
    details_text: str, diagnostic: str, returncode: int,
) -> tuple[str, str]:
    trust_only = (
        returncode == 1
        and "CSSMERR_TP_NOT_TRUSTED" in diagnostic
        and all(
            "CSSMERR_TP_NOT_TRUSTED" in line
            or line.startswith("In architecture:")
            for line in diagnostic.splitlines()
        )
    )
    if not trust_only:
        raise OSError(
            "Xcode resource seal invalid: "
            + (diagnostic or f"codesign exited {returncode}")[:500]
        )
    return details_text, diagnostic


def _xcode_bundle_identity(*, deep: bool = True) -> dict[str, object]:
    """Bind Xcode's resource manifest and require strict seal verification."""
    contents = _xcode_contents()
    if contents is None:
        raise OSError("selected Xcode bundle unavailable")
    application = contents.parent
    resources = contents / "_CodeSignature" / "CodeResources"
    main = contents / "MacOS" / "Xcode"
    # _xcode_seal raises on a real seal failure; a returned diagnostic is
    # the accepted certificate-trust-unavailable case.
    signature_details, diagnostic = _xcode_seal(application, deep=deep)
    material = {
        "application": _path_metadata_identity(application),
        "contents": _path_metadata_identity(contents),
        "developer": _path_metadata_identity(contents / "Developer"),
        "code_resources": _stable_file_identity(resources),
        "main_executable": _executable_identity(main.as_posix()),
        "info": _stable_file_identity(contents / "Info.plist"),
        "version": _stable_file_identity(contents / "version.plist"),
        "signature_details": signature_details,
        "verification_scope": "deep" if deep else "bundle",
        "seal": (
            "strictly-verified" if not diagnostic
            else "strictly-verified-certificate-trust-unavailable"
        ),
        "seal_diagnostic": diagnostic,
    }
    return {**material, "digest": _policy_digest(material)}


def _dynamic_library_roots(executable: str) -> tuple[Path, ...]:
    """Resolve mutable Mach-O library closures into small content-bound roots."""
    if sys.platform != "darwin":
        # Mach-O closures feed Seatbelt read roots; no other platform has
        # otool or a profile to feed (machine-cell runs unwrapped).
        return ()
    pending = [Path(executable).resolve()]
    seen: set[Path] = set()
    roots: list[Path] = []
    original = pending[0]
    while pending:
        binary = pending.pop()
        if binary in seen:
            continue
        seen.add(binary)
        observed = subprocess.run(
            [_otool_binary(), "-L", binary.as_posix()],
            capture_output=True, text=True, check=False,
        )
        if observed.returncode:
            continue
        for line in observed.stdout.splitlines()[1:]:
            reference = line.strip().split(" (", 1)[0]
            candidates: list[Path] = []
            if reference.startswith("/"):
                candidates.append(Path(reference))
            elif reference.startswith("@loader_path/"):
                candidates.append(
                    binary.parent / reference.removeprefix("@loader_path/"))
            elif reference.startswith("@executable_path/"):
                candidates.append(
                    original.parent
                    / reference.removeprefix("@executable_path/"))
            elif reference.startswith("@rpath/"):
                suffix = reference.removeprefix("@rpath/")
                candidates.extend((
                    binary.parent / suffix,
                    binary.parent.parent / "lib" / suffix,
                    original.parent.parent / "lib" / suffix,
                ))
            library = next(
                (candidate.resolve() for candidate in candidates
                 if candidate.exists()),
                None,
            )
            xcode = _xcode_contents()
            if (library is None
                    or (xcode is not None and library.is_relative_to(xcode))
                    or any(
                library == Path(root) or library.is_relative_to(Path(root))
                for root in _SYSTEM_READ_ROOTS
                    )):
                continue
            roots.append(library.parent)
            pending.append(library)
    return tuple(dict.fromkeys(roots))


def _direct_homebrew_openssl_config(root: Path) -> Path | None:
    """Return the formula-scoped config for a canonical Cellar dependency."""
    prefixes = (
        Path("/opt/homebrew/Cellar"),
        Path("/usr/local/Cellar"),
    )
    for cellar in prefixes:
        try:
            relative = root.relative_to(cellar)
        except ValueError:
            continue
        parts = relative.parts
        if len(parts) < 2 or ".." in parts:
            return None
        formula = parts[0]
        if not (
            formula == "openssl"
            or (formula.startswith("openssl@") and len(formula) > len("openssl@"))
        ):
            return None
        return cellar.parent / "etc" / formula / "openssl.cnf"
    return None


def _loadable_runtime_resources(
    dependency_roots: tuple[Path, ...],
) -> tuple[tuple[Path, ...], tuple[Path, ...], tuple[Path, ...]]:
    """Find exact Homebrew resources used by Python and direct Cellar roots.

    ``otool`` on the interpreter cannot see extension modules loaded later by
    imports. Inspect only the standard-library ``lib-dynload`` directory from
    an already trusted, content-bound interpreter root. Preserve absolute
    Homebrew ``opt`` spellings as Seatbelt literals while separately returning
    their resolved files for receipt identity binding. Direct dependencies
    beneath the two canonical Homebrew Cellar prefixes also retain their
    formula-scoped ``opt`` spelling for dyld, and may need OpenSSL's default
    configuration; never expose the surrounding mutable prefix.
    """
    if sys.platform != "darwin":
        return (), (), ()
    lexical_roots: dict[Path, None] = {}
    lexical_files: dict[Path, None] = {}
    bound: dict[Path, None] = {}

    # Python's stdlib HTTP server lazily reads the first installed file from
    # ``mimetypes.knownfiles`` on its first request.  Verification deliberately
    # supports repository-owned loopback servers, so expose only those exact,
    # world-readable system files and content-bind their resolved targets.
    # Never expose the surrounding /etc or /usr/local/etc directories.
    for name in _SYSTEM_MIME_TYPE_FILES:
        path = Path(name)
        if path.is_file():
            lexical_files.setdefault(path, None)
            bound.setdefault(path.resolve(strict=True), None)

    for root in dependency_roots:
        if not root.is_dir():
            continue
        for cellar in (Path("/opt/homebrew/Cellar"),
                       Path("/usr/local/Cellar")):
            try:
                relative = root.resolve().relative_to(cellar)
                formula_root = cellar.parent / "opt" / relative.parts[0]
                opt_root = formula_root / Path(*relative.parts[2:])
                if (opt_root.is_dir()
                        and opt_root.resolve(strict=True) == root.resolve()):
                    lexical_roots.setdefault(opt_root, None)
                    if formula_root.is_symlink():
                        lexical_files.setdefault(formula_root, None)
                    for entry in opt_root.iterdir():
                        if (entry.is_symlink()
                                and entry.resolve(strict=True).is_relative_to(
                                    root.resolve())):
                            lexical_files.setdefault(entry, None)
            except (IndexError, OSError, ValueError):
                continue
        direct_config = _direct_homebrew_openssl_config(root)
        if direct_config is not None and direct_config.is_file():
            lexical_files.setdefault(direct_config, None)
            bound.setdefault(direct_config.resolve(strict=True), None)
        for directory in root.glob("lib/python*/lib-dynload"):
            if not directory.is_dir():
                continue
            for module in directory.glob("*.so"):
                observed = subprocess.run(
                    [_otool_binary(), "-L", module.as_posix()],
                    capture_output=True, text=True, check=False,
                )
                if observed.returncode:
                    continue
                for line in observed.stdout.splitlines()[1:]:
                    reference = line.strip().split(" (", 1)[0]
                    path = Path(reference)
                    parts = path.parts
                    try:
                        opt_index = len(parts) - 1 - parts[::-1].index("opt")
                    except ValueError:
                        continue
                    if (not path.is_absolute() or opt_index < 2
                            or parts[opt_index - 1] not in {
                                "homebrew", "local",
                            } or not path.is_file()):
                        continue
                    formula = parts[opt_index + 1]
                    prefix = Path(*parts[:opt_index])
                    formula_root = prefix / "opt" / formula
                    lexical_roots.setdefault(formula_root, None)
                    bound.setdefault(formula_root.resolve(strict=True), None)
                    openssl_config = prefix / "etc" / formula / "openssl.cnf"
                    if formula.startswith("openssl") and openssl_config.is_file():
                        lexical_files.setdefault(openssl_config, None)
                        bound.setdefault(
                            openssl_config.resolve(strict=True), None,
                        )
    return tuple(bound), tuple(lexical_roots), tuple(lexical_files)


def _nested_developer_directory() -> Path | None:
    """Prefer the small Command Line Tools closure for nested macOS shims."""
    command_line_tools = Path("/Library/Developer/CommandLineTools")
    if all(path.exists() for path in (
        command_line_tools / "usr/bin/git",
        command_line_tools / "usr/lib/libxcrun.dylib",
    )):
        return command_line_tools.resolve()
    return _selected_developer_directory()


def _git_binary() -> str:
    developer = _nested_developer_directory()
    return (str(trusted_git_executable(developer_directory=developer))
            if developer is not None else _GIT)


def _git_argv(worktree: Path) -> list[str]:
    """The trusted Git and hardened config for one candidate tree."""
    binary = _git_binary()
    try:
        config = hardened_config(
            worktree, env=_trusted_git_env(), git_path=binary,
            config=_GIT_CONFIG, operation="verify.git", stage="candidate_tree")
    except GitInspectionError as exc:
        raise OSError(f"cannot harden Git for the candidate tree: {exc}") from exc
    return [binary, *config]


def _trusted_git_env() -> dict[str, str]:
    """Select the receipt-bound developer tools for every macOS Git shim."""
    env = {**_GIT_ENV, "xcrun_nocache": "1"}
    developer = _nested_developer_directory()
    if developer is not None:
        env["DEVELOPER_DIR"] = developer.as_posix()
    return env


def _nested_developer_tool_resources(
) -> tuple[tuple[Path, ...], tuple[Path, ...], tuple[Path, ...]]:
    """Bind the narrow selected-developer closure used by /usr/bin/git.

    Python verification suites commonly launch the macOS Git shim beneath
    the top-level interpreter. The shim loads libxcrun and then the selected
    developer Git plus its helpers and templates. Expose only those exact
    files and small trees; full Xcode receipt binding remains reserved for
    verification commands that directly use the Xcode toolchain.
    """
    developer = _nested_developer_directory()
    if developer is None:
        return (), (), ()
    file_literals = tuple(
        path for path in (
            developer / "usr/bin/git",
            developer / "usr/lib/libxcrun.dylib",
        )
        if path.is_file()
    )
    # Read scope is the WHOLE selected developer tree: git-only subpaths
    # left xcrun unable to locate SDKs and made the license check read as
    # unagreed inside the sandbox (proven empirically 2026-07-31 — a
    # git-core-only profile fails `git --version`; a whole-tree read
    # passes). Attestation binding stays narrow: the shim's entry files
    # and helper trees, exactly as before.
    roots = (developer,)
    attested_roots = tuple(
        path for path in (
            developer / "usr/libexec/git-core",
            developer / "usr/share/git-core",
        )
        if path.is_dir()
    )
    literals = (developer, *file_literals)
    bound = tuple(
        path.resolve(strict=True)
        for path in (*file_literals, *attested_roots)
    )
    return bound, roots, literals


def _darwin_user_dirs() -> tuple[Path, ...]:
    """The per-user confstr temp/cache dirs xcrun hard-requires.

    libxcrun writes its cache under _CS_DARWIN_USER_TEMP_DIR and ignores
    TMPDIR entirely; with those dirs denied, every /usr/bin/git shim call
    fails with "couldn't create cache file" and "SDK macosx cannot be
    located" (proven empirically 2026-07-31). Resolve before returning:
    Seatbelt matches post-symlink paths, and /var is a symlink to
    /private/var — the unresolved subpath silently never matches.
    """
    dirs: list[Path] = []
    for name in ("DARWIN_USER_TEMP_DIR", "DARWIN_USER_CACHE_DIR"):
        try:
            # os.confstr_names omits the darwin names on macOS builds of
            # CPython; /usr/bin/getconf resolves them reliably.
            probe = subprocess.run(
                ["/usr/bin/getconf", name],
                capture_output=True, text=True,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        value = probe.stdout.strip()
        if probe.returncode != 0 or not value or value == "undefined":
            continue
        path = Path(value)
        if path.is_dir():
            dirs.append(path.resolve())
    return tuple(dirs)


def _sealed_descendant_toolchain() -> tuple[
        tuple[Path, ...], tuple[Path, ...]]:
    """Read closure for git shims launched with a sealed environment.

    Repository code under test may spawn subprocesses with a minimal env
    (no DEVELOPER_DIR); the /usr/bin/git shim then resolves through
    /var/db/xcode_select_link to the host's selected Xcode and checks the
    license plists. Each step needs read access or the shim fails with
    "unable to load libxcrun" / "have not agreed to the Xcode license"
    (proven step-by-step 2026-07-31). Everything here is read-only Apple
    tooling and world-readable license state.
    """
    roots: list[Path] = []
    contents = _xcode_contents()
    if contents is not None:
        # Contents/ covers everything the shim ladder touches (Developer/,
        # usr/lib/libxcrun.dylib) without exposing unrelated .app siblings.
        roots.append(contents.resolve())
    literals = tuple(
        path for path in (
            Path("/var/db/xcode_select_link"),
            Path("/private/var/db/xcode_select_link"),
            Path("/Library/Preferences/com.apple.dt.Xcode.plist"),
            Path.home() / "Library/Preferences/com.apple.dt.Xcode.plist",
        )
        if path.exists()
    )
    return tuple(roots), literals


def _xcrun_cache_regexes() -> tuple[str, ...]:
    """Anchored SBPL regexes for xcrun's cache files, nothing else.

    A whole-dir darwin temp allowance would let candidate code read and
    write ambient host-user temp files; the cache-file pattern keeps the
    containment property while satisfying xcrun (proven empirically:
    git works under both DEVELOPER_DIR and sealed-env ladders with only
    this pattern allowed in the darwin dirs).
    """
    import re as _re
    return tuple(
        "^" + _re.escape(directory.as_posix()) + "/xcrun_db"
        for directory in _darwin_user_dirs()
    )


def _minimal_dependency_roots(roots: tuple[Path, ...]) -> tuple[Path, ...]:
    minimal: list[Path] = []
    for root in roots:
        resolved = root.resolve()
        if any(resolved == prior or resolved.is_relative_to(prior)
               for prior in minimal):
            continue
        minimal = [
            prior for prior in minimal
            if not prior.is_relative_to(resolved)
        ]
        minimal.append(resolved)
    return tuple(minimal)


def _command_dependencies(
    executable: str, cwd: Path,
) -> tuple[str | None, tuple[Path, ...]]:
    resolved = Path(executable).resolve()
    python_user_base, python_roots = ((None, ()) if resolved.is_relative_to(cwd.resolve())
                                    else _python_user_dependency(executable))
    trusted_prefixes = [
        *(Path(root).resolve() for root in _SYSTEM_READ_ROOTS
          if Path(root).exists()),
        *(Path(root).resolve() for root in (
            "/opt/homebrew/Cellar", "/usr/local/Cellar")
          if Path(root).exists()),
    ]
    xcode = _xcode_contents()
    if xcode is not None:
        trusted_prefixes.append(xcode)
    trusted_host = (
        not resolved.is_relative_to(cwd.resolve())
        and any(
            resolved.is_relative_to(prefix)
            for prefix in trusted_prefixes
        )
    )
    roots = [
        *python_roots,
        *(_dynamic_library_roots(executable) if trusted_host else ()),
    ]
    return python_user_base, _minimal_dependency_roots(tuple(roots))


def _host_python_runtime_dependency() -> tuple[Path, ...]:
    """Bind the fixed-child-PATH ``python3`` closure for nested interpreters.

    A verification command launched below a non-Python argv[0] — an ``sh -c``
    wrapper or a candidate script run through its shebang — still resolves
    ``python3`` from the fixed child PATH. Bind that host interpreter's
    trusted prefix, user-package, and dynamic-library roots into every
    containment profile so the nested interpreter can load extension modules
    such as sqlite3 and ssl. The closure is strictly host-derived: candidate
    executables and their load commands never participate.
    """
    try:
        resolved = Path(_resolve_executable("python3", Path("/")))
    except OSError:
        return ()
    _, python_roots = _python_user_dependency(resolved.as_posix())
    return _minimal_dependency_roots((
        *python_roots,
        *_dynamic_library_roots(resolved.as_posix()),
    ))


def _runtime_identity(
    executable: str, dependency_roots: tuple[Path, ...],
    *, xcode: bool,
    dependency_identities: list[dict[str, object]] | None = None,
) -> dict[str, object]:
    return {
        "executable": _executable_identity(executable),
        "dependencies": (
            dependency_identities
            if dependency_identities is not None
            else [_dependency_identity(path) for path in dependency_roots]
        ),
        "toolchain": _toolchain_identity(),
        "mutable_tool_roots": _mutable_tool_roots_identity(),
        "mutable_traversal": _mutable_runtime_traversal_identity(),
        "system": _system_runtime_identity(),
        "descendant_xcode": _descendant_xcode_identity(),
        "xcode": _xcode_bundle_identity() if xcode else None,
    }


def _runtime_change_message(
    before: dict[str, object], after: dict[str, object],
    unreadable: OSError | None,
) -> bytes:
    """Name what differed, so a refusal can be traced to its cause.

    The refusal used to say only that the runtime changed: five gate runs
    failed on the core in one day (2026-11-10) and none could be explained.
    """
    prefix = "verification runtime changed during execution: "
    if unreadable is not None:
        return (f"{prefix}could not be read again "
                f"({type(unreadable).__name__}: {str(unreadable)[:200]})").encode()
    parts = [key for key in sorted(before) if before[key] != after.get(key)]
    kept = after.get("dependencies") or []
    moved = [str(item.get("path")) for item in before.get("dependencies") or []
             if item not in kept][:3]
    return (prefix + ", ".join(parts) + (f" ({', '.join(moved)})" if moved else "")).encode()


_DESCENDANT_XCODE_CACHE: dict[str, object] | None = None
_DESCENDANT_XCODE_CACHED = False


def _descendant_xcode_identity() -> dict[str, object] | None:
    """Attest the selected Xcode for sealed-env descendants, if possible.

    Inside an inherited containment (nested verification) codesign cannot
    read the bundle — "bundle format unrecognized" — and the OUTER runner
    already recorded the real attestation. Record the inheritance instead
    of dying; the marker is stable so before/after identity comparison
    still detects drift in everything this level CAN see. The result is
    memoized per process: codesign on Xcode.app costs seconds and times
    out entirely under parallel-shard load, and the bundle cannot change
    identity mid-process without the before/after runtime comparison
    catching everything else anyway.
    """
    global _DESCENDANT_XCODE_CACHE, _DESCENDANT_XCODE_CACHED
    if _xcode_contents() is None:
        return None
    if os.environ.get(CONTAINMENT_MARKER_ENV) == "1":
        return {"attestation": "inherited-outer-containment"}
    if _DESCENDANT_XCODE_CACHED:
        return _DESCENDANT_XCODE_CACHE
    try:
        value: dict[str, object] | None = _xcode_bundle_identity(deep=False)
    except (OSError, subprocess.SubprocessError) as exc:
        value = {"attestation": "unavailable", "error": str(exc)[:200]}
    _DESCENDANT_XCODE_CACHE = value
    _DESCENDANT_XCODE_CACHED = True
    return value


def _mutable_runtime_traversal_roots() -> tuple[Path, ...]:
    """Directory literals needed to traverse into identity-bound Xcode roots."""
    literals: list[Path] = []
    applications = Path("/Applications")
    for root in _mutable_runtime_roots():
        if not root.is_relative_to(applications):
            continue
        current = root.parent
        while current.is_relative_to(applications):
            literals.append(current)
            if current == applications:
                break
            current = current.parent
    return tuple(dict.fromkeys(reversed(literals)))


def _path_metadata_identity(path: Path) -> dict[str, object]:
    metadata = path.lstat()
    identity: dict[str, object] = {
        "path": path.as_posix(), "device": metadata.st_dev,
        "mode": stat.S_IMODE(metadata.st_mode),
        "mtime_ns": metadata.st_mtime_ns,
    }
    # A directory is bound by its ctime, a file or link by its inode number:
    # see _directory_binding for why a directory's number cannot be used.
    if stat.S_ISDIR(metadata.st_mode):
        identity["ctime_ns"] = metadata.st_ctime_ns
    else:
        identity["inode"] = metadata.st_ino
    if stat.S_ISLNK(metadata.st_mode):
        identity["target"] = os.readlink(path)
    return identity


def _mutable_runtime_traversal_identity() -> list[dict[str, object]]:
    return [
        _path_metadata_identity(path)
        for path in _mutable_runtime_traversal_roots()
    ]


def _toolchain_identity() -> dict[str, object]:
    """Content-bind every executable the fixed child PATH can resolve."""
    executables: list[dict[str, object]] = []
    directories = []
    for value in _child_path().split(":"):
        path = Path(value)
        if not path.is_dir():
            continue
        before = path.stat()
        for entry in sorted(path.iterdir(), key=lambda item: item.name):
            try:
                resolved = entry.resolve(strict=True)
                metadata = resolved.stat()
            except OSError:
                continue
            if (not stat.S_ISREG(metadata.st_mode)
                    or not metadata.st_mode & 0o111):
                continue
            try:
                identity = _stable_file_identity(resolved)
            except PermissionError:
                # Two legitimate sources: SIP-protected system binaries,
                # and PATH symlink targets outside the active sandbox's
                # read scope (nested verification, or an unreadable
                # Caskroom target). Either way the entry cannot be
                # content-hashed; bind its metadata and say so — raising
                # here turned one unreadable PATH entry into a dead
                # verification run (2026-07-31).
                identity = {
                    "path": resolved.as_posix(), "device": metadata.st_dev,
                    "inode": metadata.st_ino,
                    "mode": stat.S_IMODE(metadata.st_mode),
                    "size": metadata.st_size, "mtime_ns": metadata.st_mtime_ns,
                    "content": (
                        "os-protected-unreadable" if any(
                            resolved == Path(root)
                            or resolved.is_relative_to(Path(root))
                            for root in ("/usr", "/bin", "/sbin", "/System")
                        ) else "outside-read-scope-unreadable"
                    ),
                }
            executables.append({
                "entry": entry.absolute().as_posix(), **identity})
        if _directory_binding(before) != _directory_binding(path.stat()):
            raise OSError(f"toolchain directory changed while hashing: {path}")
        directories.append({
            "path": path.resolve().as_posix(), "device": before.st_dev,
            "mtime_ns": before.st_mtime_ns, "ctime_ns": before.st_ctime_ns,
        })
    material = {"directories": directories, "executables": executables}
    # The digest is the integrity commitment and already covers every
    # executable's content, so the expanded list adds nothing a reader or a
    # before/after comparison can use, and nothing in the codebase consumes
    # it. Inlined it cost ~386 KB per snapshot, twice per observation and ten
    # observations per Evidence node: 536 Evidence nodes carried 229 MB of it,
    # the single largest cause of a 528 MB graph, and graph size amplifies
    # every full-history scan, backup, and read. Directories and the count
    # stay, so drift still has a coarse location and a magnitude.
    return {
        "directories": directories,
        "executable_count": len(executables),
        "digest": _policy_digest(material),
    }


def _git_value(worktree: Path, *args: str) -> str:
    result = subprocess.run([*_git_argv(worktree), f"--work-tree={worktree.resolve(strict=True)}", *args],
        cwd=worktree, env=_trusted_git_env(), capture_output=True, text=True, check=False)
    if result.returncode:
        raise OSError(result.stderr.strip() or f"git {args[0]} failed")
    return result.stdout.strip()


def _history_git(cwd: Path, *args: str, stdin: bytes | None = None, harden: bool = True) -> bytes:
    """One sealed-history Git step; receipt probes keep ``_trusted_git_env()`` unchanged."""
    env, binary = {**READ_ONLY_ENV, **_trusted_git_env()}, _git_binary()
    try:
        config = hardened_config(cwd, env=env, git_path=binary, config=_GIT_CONFIG,
            operation="verify.history", stage="candidate_tree") if harden else _GIT_CONFIG
        return git_capture(list(args), cwd=cwd, stdin=stdin, env=env, config=config,
            git_path=binary, operation="verify.history", stage=args[0])
    except GitInspectionError as exc:
        raise OSError(f"verification Git inspection failed: {exc}") from exc


def _isolate_verification_history(source: Path, scratch: Path, base: str, network: bool) -> dict:
    """Copy candidate bytes beside Git holding only ``base``, its ancestors and the candidate
    tree (as the index): no refs, reflogs, alternates or later commits reach the copy."""
    from .sandbox import check, source_digest
    source, target = source.resolve(strict=True), scratch.resolve(strict=True) / "history"
    if target.is_relative_to(source):
        raise OSError("verification history scratch must be outside the candidate")
    if _history_git(source, "rev-parse", "--verify", "--end-of-options", base + "^{commit}").strip() != base.encode():
        raise OSError("verification base is not an exact commit ID")
    tree, object_format = _history_git(source, "rev-parse", "HEAD^{tree}", "--show-object-format").decode().split()
    tracked = tuple(filter(None, os.fsdecode(_history_git(source, "ls-files", "-z")).split("\0")))
    pack = _history_git(source, "pack-objects", "--stdout", "--revs", stdin=f"{base}\n{tree}\n".encode())
    shutil.copytree(source, target, symlinks=True, ignore=shutil.ignore_patterns(".git"))
    for parent, directories, files in os.walk(target):
        for link in filter(Path.is_symlink, (Path(parent) / name for name in directories + files)):
            relative = link.relative_to(target)
            resolved = (source / relative).resolve()
            if resolved.is_relative_to(source):  # Retarget into the copy, never the checkout.
                link.unlink()
                link.symlink_to(os.path.relpath(target / resolved.relative_to(source), link.parent))
            elif relative.as_posix() in tracked:
                raise OSError(f"verification source alias escapes candidate: {relative}")
    _history_git(target, "init", "-q", "--template=", f"--object-format={object_format}", harden=False)
    _history_git(target, "index-pack", "--stdin", stdin=pack)
    (target / ".git" / "HEAD").write_text(base + "\n", encoding="ascii")
    _history_git(target, "read-tree", tree)
    guard = {"root": target, "tracked": tracked, "source_digest": source_digest(source, tracked)}
    check(guard)
    guard["seal"] = verification_seal(cwd=target, head_commit=base, network=network)
    if guard["seal"]["refs_past_base_visible"] is not False:
        raise OSError("verification history could not be sealed")
    return guard


# Each sealed history copy holds the whole candidate (~250 MB); 32 kept copies
# filled a check cell's disk (2026-11-17). A Seatbelt receipt rereads the copy,
# so a Mac keeps it.
def _drop_cell_history(containment: dict, scratch: Path) -> None:
    """Remove a check cell's sealed history copy once its command ends."""
    if containment.get("provider") == MACHINE_CELL_PROVIDER:
        shutil.rmtree(scratch / "history", ignore_errors=True)


def verification_seal(*, cwd: Path, head_commit: str, network: bool) -> dict[str, object]:
    """Observational only: ``refs_past_base_visible`` is True when a ref reaches past
    ``head_commit``, False when none does, and None when the trusted Git cannot answer."""
    try:
        result = subprocess.run(_git_argv(cwd) + ["rev-list", "--max-count=1", "--all", "--not", head_commit],
            cwd=cwd, env=_trusted_git_env(), capture_output=True, check=False, timeout=10)
        refs_past_base_visible = None if result.returncode else bool(result.stdout.strip())
    except (OSError, subprocess.TimeoutExpired):
        refs_past_base_visible = None
    return {"network_denied": not network, "refs_past_base_visible": refs_past_base_visible,
            "sealed": not network and refs_past_base_visible is False}


def _worktree_clean(worktree: Path) -> bool:
    return not _git_value(
        worktree, "status", "--porcelain=v1", "--untracked-files=all")


def _git_route_identity(worktree: Path) -> str:
    """Bind this checkout's routing and HEAD without binding unrelated refs."""
    marker = worktree.resolve() / ".git"
    rows: list[dict[str, object]] = []
    metadata = marker.lstat()
    row: dict[str, object] = {
        "path": marker.as_posix(), "device": metadata.st_dev,
        "inode": metadata.st_ino, "mode": stat.S_IMODE(metadata.st_mode),
    }
    if stat.S_ISREG(metadata.st_mode):
        row["bytes"] = marker.read_text(encoding="utf-8")
    elif not stat.S_ISDIR(metadata.st_mode):
        raise OSError("candidate .git route is neither file nor directory")
    rows.append(row)
    for root in _git_read_roots(worktree):
        root_metadata = root.lstat()
        route = {
            "path": root.as_posix(), "device": root_metadata.st_dev,
            "inode": root_metadata.st_ino,
            "mode": stat.S_IMODE(root_metadata.st_mode),
        }
        for name in ("commondir", "HEAD"):
            path = root / name
            if path.is_file():
                route[name] = path.read_text(encoding="utf-8")
        rows.append(route)
    return _policy_digest({"routes": rows})


def _referenced_command_files(
    worktree: Path, argv: list[str],
) -> list[dict[str, object]]:
    """Bind file arguments the command resolves outside the candidate tree."""
    result: list[dict[str, object]] = []
    seen: set[str] = set()
    for argument in argv[1:]:
        candidate = Path(argument)
        if not candidate.is_absolute():
            candidate = worktree / candidate
        try:
            resolved = candidate.resolve(strict=True)
        except OSError:
            continue
        if not resolved.is_file():
            continue
        name = resolved.as_posix()
        if name in seen:
            continue
        seen.add(name)
        result.append(_stable_file_identity(resolved))
    return sorted(result, key=lambda item: str(item["path"]))


def _definition_identity(
    worktree: Path, argv: list[str],
) -> dict[str, object]:
    material = {
        "runner": _stable_file_identity(Path(__file__)),
        "agentos_package": _tree_identity(Path(__file__).resolve().parents[1]),
        "referenced_files": _referenced_command_files(worktree, argv),
    }
    return {
        **material,
        "digest": _policy_digest(material),
    }


def _generated_manifest_digest(
    worktree: Path, base_commit: str, head_commit: str,
) -> str:
    """Generate the changed-file identity locally; never trust caller bytes."""
    from ..manifest import generate_manifest
    return generate_manifest(
        worktree.as_posix(), base_commit, head_commit).digest


def _output_identity(path: Path, *, evidence_root: Path) -> dict[str, object]:
    root = evidence_root.resolve(strict=True)
    metadata = path.lstat()
    if stat.S_ISLNK(metadata.st_mode):
        raise OSError("verification output cannot be a symlink")
    identity = _stable_file_identity(path)
    if not Path(str(identity["path"])).is_relative_to(root):
        raise OSError("verification output is outside its evidence root")
    return identity


def _receipt_digest(payload: dict[str, object]) -> str:
    material = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    return "sha256:" + hashlib.sha256(material).hexdigest()


def _compact_identity(value: object) -> dict[str, str]:
    """Retain only the cryptographic binding for an unread expansion."""
    return {"digest": _receipt_digest(value)}


def _compact_verification_binding(
    binding: dict[str, object], *, uses_xcode: bool,
) -> dict[str, object]:
    """Version-4 binding with paths needed for re-observation and fixed digests.

    Executable, toolchain, dependency-tree, runtime, definition, platform, and
    environment expansions are validation inputs, not graph read products.
    Keep the small directly consumed facts and enough paths to regenerate every
    expansion, then bind the regenerated values by SHA-256.
    """
    dependencies = binding.get("dependencies")
    dependency_items = dependencies if isinstance(dependencies, list) else []
    compact_dependencies = [
        {
            "path": str(item["path"]),
            "digest": _receipt_digest(item),
        }
        for item in dependency_items
        if isinstance(item, dict)
        and isinstance(item.get("path"), str)
    ]
    containment = binding.get("containment")
    compact_containment: dict[str, object] = {}
    if isinstance(containment, dict):
        compact_containment = {
            key: containment.get(key) for key in (
                "schema", "provider", "applied", "candidate_filesystem",
                "network", "network_approved", "profile_path",
                "python_user_base", "worktree_root", "scratch_root",
                "git_metadata", "git_metadata_unchanged",
                "candidate_unchanged", "lifecycle",
            )
        }
        if containment.get("provider") == MACHINE_CELL_PROVIDER:
            compact_containment.update({
                "os_enforced": containment.get("os_enforced"),
                "boundary": containment.get("boundary"),
                "run_user": containment.get("run_user"),
            })
        if containment.get("inherited") is True:
            compact_containment["inherited"] = True
        compact_containment.update({
            "uses_xcode": uses_xcode,
            "digest": _receipt_digest(containment),
        })
    executable = binding.get("executable")
    compact_executable = (
        {
            "path": str(executable["path"]),
            "digest": _receipt_digest(executable),
        }
        if isinstance(executable, dict)
        and isinstance(executable.get("path"), str)
        else {}
    )
    return {
        key: binding[key] for key in (
            "cwd", "argv", "base_commit", "head_commit", "tree",
            "manifest_digest", "candidate_before", "candidate_after",
            "git_before", "git_after", "git_route", "clean_before",
            "clean_after", "network", "timeout_seconds",
        )
    } | {
        "platform": _compact_identity(binding.get("platform")),
        "definition": _compact_identity(binding.get("definition")),
        "executable": compact_executable,
        "dependencies": compact_dependencies,
        "runtime_before": _compact_identity(binding.get("runtime_before")),
        "runtime_after": _compact_identity(binding.get("runtime_after")),
        "environment": _compact_identity(binding.get("environment")),
        "containment": compact_containment,
    }


def _validate_expanded_verification_receipt(
    receipt: object, *, cwd: Path, argv: list[str], base_commit: str,
    head_commit: str,
    evidence_root: Path, network: bool = False,
    timeout_seconds: float = 600, destinations: list[str] | None = None,
) -> bool:
    """Re-observe every reusable identity; malformed or stale proof is false."""
    try:
        if not isinstance(receipt, dict):
            return False
        binding = receipt["binding"]
        result = receipt["result"]
        output = receipt["output"]
        if (receipt.get("schema") != EXPANDED_VERIFICATION_RECEIPT_SCHEMA
                or set(receipt) != {
                    "schema", "binding", "binding_digest", "result", "output"}
                or not isinstance(binding, dict)
                or not isinstance(result, dict)
                or not isinstance(output, dict)
                or set(binding) != {
                    "cwd", "argv", "base_commit", "head_commit", "tree",
                    "manifest_digest",
                    "candidate_before", "candidate_after", "git_before",
                    "git_after", "git_route", "clean_before", "clean_after",
                    "platform", "definition", "executable", "dependencies",
                    "runtime_before", "runtime_after", "environment",
                    "network", "timeout_seconds", "containment",
                }
                or set(result) != {
                    "passed", "exit_code", "timed_out", "duration_ms",
                    "output_digest"}
                or set(output) != {"stdout", "stderr"}
                or receipt.get("binding_digest") != _receipt_digest(binding)
                or result.get("passed") is not True
                or result.get("exit_code") != 0
                or result.get("timed_out") is not False):
            return False
        root = cwd.resolve(strict=True)
        if (binding.get("cwd") != root.as_posix()
                or binding.get("argv") != argv
                or binding.get("base_commit") != base_commit
                or binding.get("head_commit") != head_commit
                or binding.get("manifest_digest")
                != _generated_manifest_digest(root, base_commit, head_commit)
                or binding.get("tree") != _git_value(
                    root, "rev-parse", "--verify", f"{head_commit}^{{tree}}")
                or binding.get("candidate_before")
                != binding.get("candidate_after")
                or binding.get("candidate_after")
                != _tracked_worktree_identity(root, head_commit)
                or binding.get("git_before") != binding.get("git_after")
                or binding.get("git_route") != _git_route_identity(root)
                or binding.get("clean_before") is not True
                or binding.get("clean_after") is not True
                or not _worktree_clean(root)
                or binding.get("platform") != _platform_identity()
                or binding.get("definition") != _definition_identity(root, argv)
                or binding.get("timeout_seconds") != float(timeout_seconds)
                or binding.get("network") != (
                    "explicitly-approved" if network else "denied")):
            return False
        containment = binding.get("containment")
        if (not isinstance(containment, dict)
                or containment.get("provider")
                not in {"seatbelt", MACHINE_CELL_PROVIDER}
                or containment.get("applied") is not True
                or containment.get("candidate_filesystem")
                not in _acceptable_candidate_filesystems(containment)
                or containment.get("candidate_unchanged") is not True
                or containment.get("git_metadata_unchanged") is not True
                or containment.get("network") != binding["network"]):
            return False
        dependencies = binding.get("dependencies")
        current_dependencies = (
            [
                _dependency_identity(Path(str(item["path"])))
                for item in dependencies if isinstance(item, dict)
            ]
            if isinstance(dependencies, list) else None
        )
        if (not isinstance(dependencies, list)
                or dependencies != current_dependencies):
            return False
        dependency_roots = tuple(
            Path(str(item["path"])) for item in dependencies)
        (
            runtime_files, runtime_read_roots, runtime_read_literals,
        ) = _loadable_runtime_resources(dependency_roots)
        (
            developer_files, developer_read_roots,
            developer_read_literals,
        ) = _nested_developer_tool_resources()
        if not set((*runtime_files, *developer_files)).issubset(
                set(dependency_roots)):
            return False
        runtime_read_roots = tuple(dict.fromkeys(
            (*runtime_read_roots, *developer_read_roots)
        ))
        runtime_read_literals = tuple(dict.fromkeys(
            (*runtime_read_literals, *developer_read_literals)
        ))
        scratch = Path(str(containment.get("scratch_root"))).resolve(strict=True)
        uv_environment, uv_roots = _uv_dependency_context(
            root, scratch, network=network, seed_cache=False,
        )
        if not set(uv_roots).issubset(set(dependency_roots)):
            return False
        runtime_after = binding.get("runtime_after")
        uses_xcode = (
            isinstance(runtime_after, dict)
            and runtime_after.get("xcode") is not None
        )
        xcode_contents = _xcode_contents()
        extra_read_roots = (
            (xcode_contents,) if xcode_contents is not None else ()
        )
        # `git_before == git_after` above proves HEAD's resolved commit and
        # every ref's value were unchanged by the verification command. Do
        # not compare that stored identity with a fresh whole-repository
        # digest here: linked worktrees share refs, objects, logs, and
        # sibling metadata, so unrelated repository activity can legitimately
        # touch the common Git directory's admin files after verification.
        # Exact candidate reuse is still bound below and above by the resolved
        # Git route, HEAD/tree, manifest, tracked bytes/modes, and clean state.
        profile, expected_containment = _containment_profile(
            worktree=root, scratch=scratch, network=network,
            dependency_roots=dependency_roots,
            extra_read_roots=extra_read_roots,
            runtime_read_roots=runtime_read_roots,
            runtime_read_literals=runtime_read_literals,
            destinations=destinations,
        )
        for key in (
            "schema", "provider", "candidate_filesystem", "network",
            "network_approved", "read_roots", "read_literals", "write_roots",
            "git_metadata_roots", "worktree_root", "scratch_root",
            "git_metadata",
        ):
            if containment.get(key) != expected_containment.get(key):
                return False
        if containment.get("provider") == MACHINE_CELL_PROVIDER:
            if (containment.get("os_enforced") is not True
                    or containment.get("boundary") != "machine"):
                return False
        launch_policy = containment.get("launch_policy")
        if (not isinstance(launch_policy, dict)
                or containment.get("profile_digest")
                != _policy_digest(launch_policy)):
            return False
        executable = _resolve_executable(argv[0], root)
        if (binding.get("executable") != _executable_identity(executable)
                or containment.get("target_identity")
                != binding.get("executable")):
            return False
        current_runtime = _runtime_identity(
            executable, dependency_roots, xcode=uses_xcode,
            dependency_identities=current_dependencies)
        if (binding.get("runtime_before") != binding.get("runtime_after")
                or binding.get("runtime_after") != current_runtime
                or binding.get("environment") != _child_env(
                    scratch,
                    python_user_base=containment.get("python_user_base"),
                    additions=uv_environment,
                    developer_directory=(
                        _selected_developer_directory()
                        if uses_xcode else _nested_developer_directory()
                    ),
                    worktree=root,
                )):
            return False
        if containment.get("provider") == MACHINE_CELL_PROVIDER:
            if (containment.get("wrapper_identity") is not None
                    or containment.get("profile_path") is not None):
                return False
            expected_launch = _machine_cell_launch_policy(
                executable=executable, argv=argv,
                target_identity=_executable_identity(executable), cwd=root,
            )
        else:
            wrapper = _configured_wrapper("seatbelt")
            if (containment.get("wrapper_identity")
                    != _executable_identity(wrapper)):
                return False
            profile_path = Path(
                str(containment.get("profile_path"))).resolve(strict=True)
            if (not profile_path.is_relative_to(
                    evidence_root.resolve(strict=True))
                    or profile_path.read_text(encoding="utf-8") != profile):
                return False
            expected_launch = {
                "schema": "seatbelt-launch-policy.v1",
                "wrapper": _executable_identity(wrapper),
                "target": _executable_identity(executable),
                "requested_argv0": argv[0],
                "target_argv": [executable, *argv[1:]],
                "read_roots": list(expected_containment["read_roots"]),
                "read_literals": list(expected_containment["read_literals"]),
                "write_roots": list(expected_containment["write_roots"]),
                "git_metadata_roots":
                    list(expected_containment["git_metadata_roots"]),
                "working_directory": root.as_posix(),
                "options": ["-f", profile_path.as_posix()],
                "network_filter": _network_filter_label(
                    network, destinations,
                ),
                "process_group": "private",
                "profile_sha256": hashlib.sha256(profile.encode()).hexdigest(),
            }
        if launch_policy != expected_launch:
            return False
        observed_output = {
            stream: _output_identity(
                Path(str(output[stream]["path"])),
                evidence_root=evidence_root,
            )
            for stream in ("stdout", "stderr")
        }
        if (output != observed_output
                or output["stdout"]["path"] == output["stderr"]["path"]):
            return False
        return result.get("output_digest") == _receipt_digest(observed_output)
    except (
        KeyError, OSError, subprocess.TimeoutExpired, TypeError, ValueError,
    ):
        return False


def _receipt_binding_matches(binding: dict, expected: dict) -> bool:
    """Name a failed binding without logging receipt contents or secrets."""
    for field, value in expected.items():
        observed = binding.get(field)
        if observed != value or isinstance(value, bool) and observed is not value:
            logging.getLogger(__name__).warning(
                "verification.receipt_invalid: binding.%s differs", field)
            return False
    return True


def _validate_compact_verification_receipt(
    receipt: object, *, cwd: Path, argv: list[str], base_commit: str,
    head_commit: str, evidence_root: Path, network: bool = False,
    timeout_seconds: float = 600, destinations: list[str] | None = None,
) -> bool:
    """Fail closed by regenerating every expansion represented by a v4 digest."""
    stage = "receipt.shape"
    try:
        if not isinstance(receipt, dict):
            return False
        binding = receipt["binding"]
        result = receipt["result"]
        output = receipt["output"]
        binding_keys = {
            "cwd", "argv", "base_commit", "head_commit", "tree",
            "manifest_digest", "candidate_before", "candidate_after",
            "git_before", "git_after", "git_route", "clean_before",
            "clean_after", "platform", "definition", "executable",
            "dependencies", "runtime_before", "runtime_after", "environment",
            "network", "timeout_seconds", "containment",
        }
        result_keys = {
            "passed", "exit_code", "timed_out", "duration_ms",
            "output_digest",
        }
        lifecycle_result_keys = result_keys | {
            "stdout_truncated", "stderr_truncated",
            "descendant_survivors_reaped", "reap_forced",
        }
        if (receipt.get("schema") != VERIFICATION_RECEIPT_SCHEMA
                or set(receipt) != {
                    "schema", "binding", "binding_digest", "result", "output"}
                or not isinstance(binding, dict)
                or set(binding) != binding_keys
                or not isinstance(result, dict)
                or set(result) not in {frozenset(result_keys),
                                      frozenset(lifecycle_result_keys)}
                or not isinstance(output, dict)
                or set(output) != {"stdout", "stderr"}
                or receipt.get("binding_digest") != _receipt_digest(binding)
                or result.get("passed") is not True
                or result.get("exit_code") != 0
                or result.get("timed_out") is not False):
            return False
        stage = "candidate"
        root = cwd.resolve(strict=True)
        if not _receipt_binding_matches(binding, {
            "cwd": root.as_posix(), "argv": argv,
            "base_commit": base_commit, "head_commit": head_commit,
            "clean_before": True, "clean_after": True,
            "timeout_seconds": float(timeout_seconds),
            "network": "explicitly-approved" if network else "denied",
        }):
            return False
        if not _worktree_clean(root):
            logging.getLogger(__name__).warning(
                "verification.receipt_invalid: candidate.clean differs")
            return False
        stage = "definition"
        definition = _compact_identity(_definition_identity(root, argv))
        stage = "candidate.identity"
        if not _receipt_binding_matches(binding, {
            "manifest_digest": _generated_manifest_digest(root, base_commit, head_commit),
            "tree": _git_value(root, "rev-parse", "--verify", f"{head_commit}^{{tree}}"),
            "candidate_before": binding.get("candidate_after"),
            "candidate_after": _tracked_worktree_identity(root, head_commit),
            "git_before": binding.get("git_after"), "git_route": _git_route_identity(root),
            "platform": _compact_identity(_platform_identity()),
            "definition": definition,
        }):
            return False

        stage = "dependencies"
        dependencies = binding.get("dependencies")
        if not isinstance(dependencies, list) or any(
            not isinstance(item, dict)
            or set(item) != {"path", "digest"}
            or not isinstance(item.get("path"), str)
            or not isinstance(item.get("digest"), str)
            for item in dependencies
        ):
            return False
        current_dependencies = [
            _dependency_identity(Path(str(item["path"])))
            for item in dependencies
        ]
        if not _receipt_binding_matches(binding, {"dependencies": [
            {"path": str(identity["path"]), "digest": _receipt_digest(identity)}
            for identity in current_dependencies
        ]}):
            return False
        dependency_roots = tuple(
            Path(str(item["path"])) for item in dependencies)
        (
            runtime_files, runtime_read_roots, runtime_read_literals,
        ) = _loadable_runtime_resources(dependency_roots)
        (
            developer_files, developer_read_roots, developer_read_literals,
        ) = _nested_developer_tool_resources()
        if not set((*runtime_files, *developer_files)).issubset(
                set(dependency_roots)):
            return False
        runtime_read_roots = tuple(dict.fromkeys(
            (*runtime_read_roots, *developer_read_roots)
        ))
        runtime_read_literals = tuple(dict.fromkeys(
            (*runtime_read_literals, *developer_read_literals)
        ))

        stage = "containment"
        containment = binding.get("containment")
        compact_containment_keys = {
            "schema", "provider", "applied", "candidate_filesystem",
            "network", "network_approved", "profile_path",
            "python_user_base", "worktree_root", "scratch_root",
            "git_metadata", "git_metadata_unchanged", "candidate_unchanged",
            "uses_xcode", "digest",
        }
        provider = (
            containment.get("provider")
            if isinstance(containment, dict) else None
        )
        provider_keys = (
            {"os_enforced", "boundary", "run_user"}
            if provider == MACHINE_CELL_PROVIDER else set()
        )
        observed_containment_keys = (
            set(containment) - {"inherited"}
            if isinstance(containment, dict) else set()
        )
        has_lifecycle = "lifecycle" in observed_containment_keys
        has_lifecycle_result = set(result) == lifecycle_result_keys
        if (not isinstance(containment, dict)
                or observed_containment_keys not in {
                    frozenset(compact_containment_keys | provider_keys),
                    frozenset(
                        compact_containment_keys
                        | provider_keys | {"lifecycle"},
                    ),
                }
                or provider not in {"seatbelt", MACHINE_CELL_PROVIDER}
                or containment.get("applied") is not True
                or containment.get("candidate_filesystem")
                not in _acceptable_candidate_filesystems(containment)
                or containment.get("candidate_unchanged") is not True
                or containment.get("git_metadata_unchanged") is not True
                or containment.get("network") != binding["network"]
                or has_lifecycle != has_lifecycle_result
                or not isinstance(containment.get("uses_xcode"), bool)
                or (provider == MACHINE_CELL_PROVIDER
                    and (containment.get("os_enforced") is not True
                         or containment.get("boundary") != "machine"))):
            return False
        scratch = Path(
            str(containment.get("scratch_root"))).resolve(strict=True)
        from . import sandbox as dependency_verification
        dependency_copy = dependency_verification.observe(argv, root, scratch,
            run_user=_machine_cell_run_user(containment) if provider == MACHINE_CELL_PROVIDER else None)
        command_cwd = dependency_copy['root'] if dependency_copy else scratch / "history"
        uv_environment, uv_roots = _uv_dependency_context(
            root, scratch, network=network, seed_cache=False,
        )
        if dependency_copy:
            uv_environment.update(dependency_copy['environment'])
        if not set(uv_roots).issubset(set(dependency_roots)):
            return False
        uses_xcode = bool(containment["uses_xcode"])
        xcode_contents = _xcode_contents()
        extra_read_roots = (
            (xcode_contents,) if xcode_contents is not None else ()
        )
        profile, current_containment = _containment_profile(
            worktree=root, scratch=scratch, network=network,
            dependency_roots=dependency_roots,
            extra_read_roots=extra_read_roots,
            runtime_read_roots=runtime_read_roots,
            runtime_read_literals=runtime_read_literals,
            destinations=destinations,
        )
        profile = dependency_verification.attach(profile, current_containment, dependency_copy)
        executable = _resolve_executable(argv[0], root)
        current_executable = _executable_identity(executable)
        if binding.get("executable") != {
            "path": str(current_executable["path"]),
            "digest": _receipt_digest(current_executable),
        }:
            return False
        if provider == MACHINE_CELL_PROVIDER:
            if containment.get("profile_path") is not None:
                return False
            current_containment.update({
                "profile_path": None,
                "python_user_base": containment.get("python_user_base"),
                "target_identity": current_executable,
                "wrapper_identity": None,
                "run_user": _machine_cell_run_user(containment),
            })
            launch_policy = _machine_cell_launch_policy(
                executable=executable, argv=argv, target_identity=current_executable, cwd=root,
                run_user=current_containment["run_user"])
        else:
            profile_path = Path(
                str(containment.get("profile_path"))).resolve(strict=True)
            if (not profile_path.is_relative_to(
                    evidence_root.resolve(strict=True))
                    or profile_path.read_text(encoding="utf-8") != profile):
                return False
            wrapper = _configured_wrapper("seatbelt")
            current_containment.update({
                "profile_path": profile_path.as_posix(),
                "python_user_base": containment.get("python_user_base"),
                "target_identity": current_executable,
                "wrapper_identity": _executable_identity(wrapper),
            })
            launch_policy = _seatbelt_launch_policy(
                wrapper=current_containment["wrapper_identity"], executable=executable, argv=argv,
                containment=current_containment, command_cwd=command_cwd, profile_path=profile_path,
                profile=profile, network=network, destinations=destinations)
        current_containment.update({
            "launch_policy": launch_policy,
            "profile_digest": _policy_digest(launch_policy),
            "applied": True,
            "git_metadata_unchanged": True,
            "candidate_unchanged": True,
        })
        if has_lifecycle:
            current_containment["lifecycle"] = _verification_lifecycle_policy()
        if (containment.get("inherited") is True
                and os.environ.get(CONTAINMENT_MARKER_ENV) == "1"
                and os.environ.get(CONTAINMENT_PROFILE_ENV)
                == CONTAINMENT_PROFILE_VERSION):
            # Mirror the runner's inherited-containment recording so the
            # reconstruction matches what a nested run truthfully wrote.
            current_containment["inherited"] = True
            current_containment["candidate_filesystem"] = (
                "inherited-outer-write-containment")
        expected_compact_containment = {
            key: current_containment.get(key) for key in (
                "schema", "provider", "applied", "candidate_filesystem",
                "network", "network_approved", "profile_path",
                "python_user_base", "worktree_root", "scratch_root",
                "git_metadata", "git_metadata_unchanged",
                "candidate_unchanged",
            )
        } | ({
            "os_enforced": current_containment.get("os_enforced"),
            "boundary": current_containment.get("boundary"),
            "run_user": current_containment.get("run_user"),
        } if provider == MACHINE_CELL_PROVIDER else {}) | ({
             "lifecycle": current_containment.get("lifecycle")}
             if has_lifecycle else {}) | ({"inherited": True}
             if current_containment.get("inherited") is True else {}) | {
            "uses_xcode": uses_xcode,
            "digest": _receipt_digest({
                key: current_containment.get(key) for key in (
                    "schema", "provider", "applied",
                    "candidate_filesystem", "network", "network_approved",
                    "profile_digest", "profile_path", "python_user_base",
                    "read_roots", "read_literals", "write_roots",
                    "git_metadata_roots", "worktree_root", "scratch_root",
                    "git_metadata", "git_metadata_unchanged",
                    "candidate_unchanged", "target_identity",
                    "wrapper_identity", "launch_policy",
                )
            } | ({
                "os_enforced": current_containment.get("os_enforced"),
                "boundary": current_containment.get("boundary"),
                "run_user": current_containment.get("run_user"),
            } if provider == MACHINE_CELL_PROVIDER else {}) | (
                {"lifecycle": current_containment.get("lifecycle")}
                if has_lifecycle else {}
            ) | (
                {"inherited": True}
                if current_containment.get("inherited") is True else {}
            )),
        }
        if not _receipt_binding_matches(binding, {"containment": expected_compact_containment}):
            return False

        stage = "environment"
        current_environment = _child_env(
            scratch,
            python_user_base=containment.get("python_user_base"),
            # Mirror the runner's execution additions exactly: since
            # 93272f13 the recorded child environment carries the
            # seam-trace sink at its fixed scratch location, so the
            # reconstruction must too or every compact receipt fails
            # review admission with verification.receipt_invalid.
            additions={
                **uv_environment,
                SINK_ENV: (scratch / "seam-trace.jsonl").as_posix(),
                **_machine_cell_child_env(provider),
            },
            developer_directory=(
                _selected_developer_directory()
                if uses_xcode else _nested_developer_directory()
            ),
            worktree=command_cwd,
        )
        stage = "runtime"
        current_runtime = _runtime_identity(
            executable, dependency_roots, xcode=uses_xcode,
            dependency_identities=current_dependencies,
        )
        if not _receipt_binding_matches(binding, {
            "runtime_before": binding.get("runtime_after"),
            "runtime_after": _compact_identity(current_runtime),
            "environment": _compact_identity(current_environment),
        }):
            return False
        stage = "output"
        observed_output = {
            stream: _output_identity(
                Path(str(output[stream]["path"])),
                evidence_root=evidence_root,
            )
            for stream in ("stdout", "stderr")
        }
        if (output != observed_output
                or output["stdout"]["path"] == output["stderr"]["path"]):
            return False
        if has_lifecycle_result:
            lifecycle = containment.get("lifecycle")
            if (not isinstance(lifecycle, dict)
                    or not isinstance(result.get("stdout_truncated"), bool)
                    or not isinstance(result.get("stderr_truncated"), bool)
                    or isinstance(
                        result.get("descendant_survivors_reaped"), bool)
                    or not isinstance(
                        result.get("descendant_survivors_reaped"), int)
                    or int(result["descendant_survivors_reaped"]) < 0
                    or not isinstance(result.get("reap_forced"), bool)
                    or result.get("descendant_survivors_reaped") != 0
                    or result.get("reap_forced") is not False):
                return False
            limit = int(lifecycle["capture_limit_bytes"])
            for stream in ("stdout", "stderr"):
                path = Path(str(output[stream]["path"]))
                marker = _truncation_marker(limit)
                with path.open("rb") as handle:
                    handle.seek(max(0, path.stat().st_size - len(marker)))
                    has_marker = handle.read() == marker
                was_truncated = result.get(f"{stream}_truncated")
                if (path.stat().st_size > limit
                        or was_truncated and (
                            path.stat().st_size != limit or not has_marker)):
                    return False
        return result.get("output_digest") == _receipt_digest(observed_output)
    except (
        KeyError, OSError, subprocess.TimeoutExpired, TypeError, ValueError,
    ) as exc:
        logging.getLogger(__name__).warning(
            "verification.receipt_invalid: %s unavailable (%s)", stage, type(exc).__name__)
        return False


_REMOTE_PROFILE_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")


def _foreign_receipt_validator(containment: object):
    """The validator for a receipt another boundary produced, or None.

    An SSH host's receipt (``mode == "remote"``) and a disposable check
    cell's receipt (``provider == machine-cell`` on a host without that
    boundary) cannot be re-derived here; each has its own validator.
    """
    if not isinstance(containment, dict):
        return None
    if containment.get("mode") == "remote":
        return lambda receipt, **_facts: _validate_remote_verification_receipt(receipt)
    if (containment.get("provider") == MACHINE_CELL_PROVIDER
            and _containment_provider()[0] != MACHINE_CELL_PROVIDER):
        from .fly_verify import validate_cell_receipt
        return validate_cell_receipt
    return None


def _validate_remote_verification_receipt(receipt: object) -> bool:
    """Accept a ``containment.mode == "remote"`` receipt only with complete
    attestation facts (host identity, profile digest).

    A remote host cannot be re-observed from this process, so this checks
    structure and tamper-evidence only -- it never re-derives a local
    Seatbelt profile for a filesystem this process cannot see. A receipt
    claiming remote mode without both attestation facts is rejected.
    """
    try:
        if not isinstance(receipt, dict):
            return False
        binding = receipt.get("binding")
        result = receipt.get("result")
        output = receipt.get("output")
        if (receipt.get("schema") not in VERIFICATION_RECEIPT_SCHEMAS
                or set(receipt) != {
                    "schema", "binding", "binding_digest", "result", "output"}
                or not isinstance(binding, dict)
                or not isinstance(result, dict)
                or not isinstance(output, dict)
                or receipt.get("binding_digest") != _receipt_digest(binding)
                or result.get("passed") is not True
                or result.get("exit_code") != 0
                or result.get("timed_out") is not False):
            return False
        containment = binding.get("containment")
        if not isinstance(containment, dict) or containment.get("mode") != "remote":
            return False
        host_identity = containment.get("host_identity")
        profile_digest = containment.get("profile_digest")
        if (not isinstance(host_identity, str) or not host_identity
                or not isinstance(profile_digest, str)
                or not _REMOTE_PROFILE_DIGEST.fullmatch(profile_digest)):
            return False
        return True
    except (KeyError, TypeError, ValueError):
        return False


def validate_verification_receipt(
    receipt: object, *, cwd: Path, argv: list[str], base_commit: str,
    head_commit: str, evidence_root: Path, network: bool = False,
    timeout_seconds: float = 600, destinations: list[str] | None = None,
) -> bool:
    """Validate current compact or historical expanded verification proof."""
    binding = receipt.get("binding") if isinstance(receipt, dict) else None
    containment = binding.get("containment") if isinstance(binding, dict) else None
    foreign = _foreign_receipt_validator(containment)
    if foreign is not None:
        return foreign(receipt, cwd=cwd, argv=argv, base_commit=base_commit,
                       head_commit=head_commit, network=network, timeout_seconds=timeout_seconds)
    schema = receipt.get("schema") if isinstance(receipt, dict) else None
    validator = (
        _validate_compact_verification_receipt
        if schema == VERIFICATION_RECEIPT_SCHEMA
        else _validate_expanded_verification_receipt
        if schema == EXPANDED_VERIFICATION_RECEIPT_SCHEMA
        else None
    )
    if validator is None:
        return False
    return validator(
        receipt, cwd=cwd, argv=argv, base_commit=base_commit,
        head_commit=head_commit, evidence_root=evidence_root, network=network,
        timeout_seconds=timeout_seconds, destinations=destinations,
    )


def _configured_wrapper(provider: str) -> str:
    """Resolve the host-configured boundary; candidate paths never participate."""
    candidate = SANDBOX_EXEC if provider == "seatbelt" else None
    if not candidate or not Path(candidate).is_absolute():
        raise FileNotFoundError(f"trusted {provider} wrapper unavailable")
    return Path(candidate).resolve(strict=True).as_posix()


def _machine_cell_launch_policy(
    *, executable: str, argv: list[str], target_identity: dict[str, object],
    cwd: Path, run_user: dict[str, object] | None = None,
) -> dict[str, object]:
    """Receipt the direct launch whose outer boundary is the whole machine;
    ``run_user`` is the identity a trusted cell parent drops to at this launch."""
    return {
        "schema": "machine-cell-launch-policy.v1",
        "wrapper": None,
        "target": target_identity,
        "requested_argv0": argv[0],
        "target_argv": [executable, *argv[1:]],
        "working_directory": cwd.as_posix(),
        "options": [],
        "boundary": "machine",
        "process_group": "private",
        "run_user": run_user,
    }


def _machine_cell_run_user(containment: dict[str, object]) -> dict[str, object] | None:
    """The recorded run user: None or one exact unprivileged drop record, else ValueError."""
    value = containment.get("run_user")
    if value is None:
        return None
    well_formed = (isinstance(value, dict) and set(value) == {"uid", "gid", "groups", "no_new_privs"}
                   and all(type(value[key]) is int and value[key] > 0 for key in ("uid", "gid"))
                   and value["groups"] == [] and value["no_new_privs"] is True)
    if not well_formed:
        raise ValueError("machine-cell run_user record malformed")
    return dict(value)


def _machine_cell_child_env(provider: str) -> dict[str, str]:
    # The candidate's git runs unprivileged in a repository the trusted cell
    # parent owns; git would otherwise refuse the other owner's directory.
    return ({"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "safe.directory", "GIT_CONFIG_VALUE_0": "*"}
            if provider == MACHINE_CELL_PROVIDER else {})


def _seatbelt_launch_policy(*, wrapper, executable: str, argv: list[str], containment: dict[str, object],
                            command_cwd: Path, profile_path: Path, profile: str, network: bool, destinations):
    return {
        "schema": "seatbelt-launch-policy.v1",
        "wrapper": wrapper,
        "target": containment["target_identity"],
        "requested_argv0": argv[0],
        "target_argv": [executable, *argv[1:]],
        "read_roots": list(containment["read_roots"]),
        "read_literals": list(containment["read_literals"]),
        "write_roots": list(containment["write_roots"]),
        "git_metadata_roots": list(containment["git_metadata_roots"]),
        "working_directory": command_cwd.as_posix(),
        "options": ["-f", profile_path.as_posix()],
        "network_filter": _network_filter_label(network, destinations),
        "process_group": "private",
        "profile_sha256": hashlib.sha256(profile.encode()).hexdigest(),
    }


def _network_filter_label(network: bool, destinations: list[str] | None) -> str:
    # Preserve the historical receipt bytes for every legacy loopback profile.
    if destinations is not None:
        return "destinations"
    return "approved" if network else "loopback-only"


def _seatbelt_profile(
    readable: list[str], readable_literals: list[str],
    writable: list[str], immutable_git: list[str], network: bool,
    cache_regexes: tuple[str, ...] = (),
    destinations: list[str] | None = None,
) -> str:
    lines = [
        "(version 1)",
        '(import "system.sb")',
        "(allow default)",
        ";; repository code cannot read ambient host-user files",
        "(deny file-read*)",
        "(allow file-read-metadata)",
        *[f'(allow file-read* (regex #"{pattern}"))'
          for pattern in cache_regexes],
        "(allow file-read*",
        *[f"    (subpath {_sbpl_string(path)})" for path in readable],
        *[f"    (literal {_sbpl_string(path)})" for path in readable_literals],
        *[f"    (literal {_sbpl_string(path)})" for path in _READABLE_DEVICES],
        ")",
        "(deny file-write*)",
        '(allow file-write* (literal "/dev/null"))',
        *[f'(allow file-write* (regex #"{pattern}"))'
          for pattern in cache_regexes],
        "(allow file-write*",
        *[f"    (subpath {_sbpl_string(path)})" for path in writable],
        ")",
        ";; candidate Git routing and identity are immutable during verification",
        "(deny file-write*",
        *[f"    (literal {_sbpl_string(path)})" for path in immutable_git],
        *[f"    (subpath {_sbpl_string(path)})" for path in immutable_git],
        ")",
    ]
    if destinations is not None:
        # A mission that never asked for external network keeps the legacy
        # loopback-only cell even when its envelope carries an empty enforced
        # destination list; the fully denied shape is reserved for a mission
        # that requested network and was granted none (mission
        # 01M2NF21MWW23ZCKK82VKM1WJZ lost its loopback test server, 2026-09-16).
        lines.extend([
            "(deny network*)",
            *_loopback_rules(network, destinations),
            *[
                "(allow network-bind (local unix-socket "
                f"(subpath {_sbpl_string(path)})))"
                for path in writable
            ],
            *[
                "(allow network-outbound (remote unix-socket "
                f"(subpath {_sbpl_string(path)})))"
                for path in writable
            ],
            *[
                _seatbelt_network_rule(destination)
                for destination in destinations
            ],
        ])
    elif not network:
        # External egress stays denied; loopback stays open so verification
        # can exercise the repository's own HTTP servers (test_server,
        # test_response_shape_parity) — a full deny made every socket-binding
        # suite unverifiable inside missions (cockpit mission, 2026-07-29).
        lines.extend([
            "(deny network*)",
            *_LOOPBACK_RULES,
            *[
                "(allow network-bind (local unix-socket "
                f"(subpath {_sbpl_string(path)})))"
                for path in writable
            ],
            *[
                "(allow network-outbound (remote unix-socket "
                f"(subpath {_sbpl_string(path)})))"
                for path in writable
            ],
        ])
    return "\n".join(lines) + "\n"


def _add_formula_openssl_configs(literals: list[str], roots) -> None:
    """A PATH tool such as node links Homebrew OpenSSL, which opens its
    formula config at startup. Expose only that exact file, never the
    surrounding etc directory."""
    for config in map(_direct_homebrew_openssl_config, roots):
        if config is not None and config.is_file() and config.as_posix() not in literals:
            literals.append(config.as_posix())


def _containment_profile(
    *,
    worktree: Path,
    scratch: Path,
    network: bool,
    dependency_roots: tuple[Path, ...] = (),
    extra_read_roots: tuple[Path, ...] = (),
    runtime_read_roots: tuple[Path, ...] = (),
    runtime_read_literals: tuple[Path, ...] = (),
    destinations: list[str] | None = None,
) -> tuple[str, dict[str, object]]:
    target_roots = _mutable_runtime_target_roots()
    readable = _minimal_roots(_resolved_existing((
        worktree,
        *[Path(root) for root in _SYSTEM_READ_ROOTS],
        *_mutable_runtime_roots(),
        *target_roots,
        *dependency_roots,
        *extra_read_roots,
        scratch,
    )))
    sealed_roots, sealed_literals = _sealed_descendant_toolchain()
    readable = _minimal_roots([
        *readable,
        *(path.as_posix() for path in runtime_read_roots),
        *(path.as_posix() for path in sealed_roots),
    ])
    writable = _minimal_roots(_resolved_existing((scratch,)))
    readable_literals = [
        path.as_posix() for path in (
            *_mutable_runtime_traversal_roots(), *runtime_read_literals,
            *sealed_literals,
        )
    ]
    _add_formula_openssl_configs(readable_literals, target_roots)
    immutable_git = [*_git_immutable_roots(worktree), str(scratch / "history")]
    cache_regexes = _xcrun_cache_regexes()
    profile = _seatbelt_profile(
        readable, readable_literals, writable, immutable_git, network,
        cache_regexes=cache_regexes, destinations=destinations)
    profile += "".join(f"(deny file-read* (subpath {_sbpl_string(path)}))\n" for path in _git_immutable_roots(worktree))
    provider, available = _containment_provider()
    evidence: dict[str, object] = {
        "schema": "verification-containment.v1",
        "provider": provider,
        "available": available,
        "os_enforced": available,
        "candidate_filesystem": (
            "identity-checked"
            if provider == MACHINE_CELL_PROVIDER else "read-only"
        ),
        "network": "explicitly-approved" if network else "denied",
        "network_approved": network,
        "network_destinations_enforced": destinations is not None,
        "network_destinations_allowed": (
            list(destinations) if destinations is not None else None),
        "read_roots": readable,
        "read_literals": readable_literals,
        "write_roots": writable,
        "cache_regexes": list(cache_regexes),
        "git_metadata_roots": immutable_git,
        "worktree_root": worktree.resolve().as_posix(),
        "scratch_root": scratch.resolve().as_posix(),
        "git_metadata": "read-only-identity-checked",
        "git_metadata_unchanged": None,
        "candidate_unchanged": None,
        "profile_digest": "sha256:" + hashlib.sha256(profile.encode()).hexdigest(),
        "applied": False,
    }
    if provider == MACHINE_CELL_PROVIDER:
        evidence["boundary"] = "machine"
    return profile, evidence


def _resolve_executable(command: str, cwd: Path) -> str:
    """Resolve path-bearing commands from candidate cwd, and launch that target."""
    if "/" in command:
        candidate = Path(command)
        if not candidate.is_absolute():
            candidate = cwd / candidate
        resolved = candidate.resolve(strict=True)
    else:
        located = shutil.which(command, path=_child_path())
        if located is None:
            raise FileNotFoundError(command)
        candidate = Path(located)
        resolved = candidate.resolve(strict=True)
        if resolved.parent == Path("/usr/bin"):
            developer_tool = _selected_developer_tool(resolved.name)
            if developer_tool is not None:
                resolved = developer_tool
    if not resolved.is_file():
        raise FileNotFoundError(command)
    from .sandbox import python_launch_path
    return python_launch_path(candidate, resolved, cwd)


def _python_user_dependency(executable: str) -> tuple[str | None, tuple[Path, ...]]:
    """Bind host Python dependencies without executing venv startup hooks."""
    from .sandbox import python_dependencies
    allowed = {Path(value).resolve() for value in _MUTABLE_TOOL_ROOTS if Path(value).is_dir()}
    return python_dependencies(executable,
        system_roots=tuple(Path(root) for root in _resolved_existing(tuple(Path(root) for root in _SYSTEM_READ_ROOTS))),
        tool_roots=tuple(root for root in _mutable_runtime_roots() if root in allowed),
        probe_env={**_GIT_ENV, "HOME": Path.home().as_posix()})


@lru_cache(maxsize=1)
def _host_python_user_base() -> str | None:
    """Return the fixed-PATH Python user base used by test-lane commands."""
    try:
        executable = _resolve_executable("python3", Path.cwd())
    except (FileNotFoundError, OSError):
        return None
    return _python_user_dependency(executable)[0]


def _verification_lifecycle_policy() -> dict[str, int | float]:
    return {
        "capture_limit_bytes": MAX_CAPTURE_BYTES,
        "rlimit_address_bytes": get_int("verify.rlimit_address_bytes"),
        "rlimit_nproc": get_int("verify.rlimit_nproc"),
        "term_grace_seconds": TERM_GRACE_SECONDS,
        "post_kill_reap_seconds": POST_KILL_REAP_SECONDS,
    }


def _truncation_marker(limit: int) -> bytes:
    return (
        f"\n[agentos: verification output truncated at {limit} bytes]\n"
    ).encode()


def _write_capped_bytes(path: Path, payload: bytes, *, limit: int) -> bool:
    """Write one bounded output artifact and return whether bytes were lost."""
    marker = _truncation_marker(limit)
    truncated = len(payload) > limit
    if truncated:
        payload = payload[:max(0, limit - len(marker))] + marker[:limit]
    path.write_bytes(payload)
    return truncated


class _CappedCapture:
    """Drain one child pipe continuously into a fixed-size evidence file."""

    def __init__(self, path: Path, *, limit: int) -> None:
        self.path = path
        self.limit = limit
        self.read_fd, self.write_fd = os.pipe()
        os.set_blocking(self.read_fd, False)
        self.truncated = False
        self._started = False
        self._stop = threading.Event()
        self._fd_lock = threading.Lock()
        self._read_closed = False
        self._thread = threading.Thread(target=self._pump, daemon=True)

    def start(self) -> None:
        self._started = True
        self._thread.start()

    def close_parent_writer(self) -> None:
        try:
            os.close(self.write_fd)
        except OSError:
            pass

    def force_close(self) -> None:
        # Let the pump retain already-buffered evidence before closing its fd.
        self._stop.set()

    def _close_reader(self) -> None:
        """Close the pipe reader exactly once, including across pump races."""
        with self._fd_lock:
            if self._read_closed:
                return
            try:
                os.close(self.read_fd)
            except OSError:
                pass
            self._read_closed = True

    def _pump(self) -> None:
        marker = _truncation_marker(self.limit)
        try:
            destination = self.path.open("w+b", buffering=0)
        except OSError:
            self._close_reader()
            return
        with destination:
            captured = 0
            while not (self._stop.is_set() and self.truncated):
                try:
                    chunk = os.read(self.read_fd, 65_536)
                except BlockingIOError:
                    if self._stop.is_set():
                        break
                    self._stop.wait(0.01)
                    continue
                except OSError:
                    break
                if not chunk:
                    break
                writable = min(len(chunk), max(0, self.limit - captured))
                destination.write(chunk[:writable])
                captured += writable
                if writable < len(chunk):
                    self.truncated = True
                    marker_start = max(0, self.limit - len(marker))
                    destination.seek(marker_start)
                    destination.write(marker[:self.limit - marker_start])
                    destination.truncate(self.limit)
        self._close_reader()

    def finish(self, *, timeout: float = POST_KILL_REAP_SECONDS) -> None:
        if not self._started:
            self._close_reader()
            self.path.write_bytes(b"")
            return
        self._thread.join(timeout=max(0.0, timeout))
        if self._thread.is_alive():
            self.force_close()
            # The nonblocking pump stops at EOF, an empty pipe, or the capture
            # bound. Join that drain before hashing or reading the evidence.
            self._thread.join()


class _ContainedProcessResult(NamedTuple):
    exit_code: int
    stdout: bytes
    stderr: bytes
    timed_out: bool
    stdout_truncated: bool
    stderr_truncated: bool
    descendant_survivors_reaped: int
    reap_forced: bool
    # The unprivileged identity applied at launch, or None (trusted-parent
    # machine cells only; the drop completed before the command executed).
    run_user: dict[str, object] | None = None


_PROC_UID_ONLY = 4


def _uid_process_count() -> int:
    """Processes already owned by this uid — the RLIMIT_NPROC baseline.

    Uses libproc directly rather than spawning ps: this runs on the
    launch path of every verification, and a subprocess here would both
    cost a fork and hide inside any test that fakes Popen.
    """
    if sys.platform != "darwin":
        return 0
    try:
        import ctypes
        libproc = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
        list_pids = libproc.proc_listpids
        list_pids.restype = ctypes.c_int
        uid = os.getuid()
        needed = list_pids(_PROC_UID_ONLY, uid, None, 0)
        if needed <= 0:
            return 0
        slots = needed // ctypes.sizeof(ctypes.c_uint32)
        buffer = (ctypes.c_uint32 * slots)()
        written = list_pids(
            _PROC_UID_ONLY, uid, ctypes.byref(buffer), ctypes.sizeof(buffer))
        if written <= 0:
            return 0
        return written // ctypes.sizeof(ctypes.c_uint32)
    except Exception:
        return 0


def _rlimit_preexec(lifecycle: dict[str, int | float]):
    # RLIMIT_NPROC counts every process owned by the UID, not just this
    # run's descendants. A fixed cap therefore bricks verification on any
    # workstation already running more processes than the cap: the child
    # dies instantly with "fork: Resource temporarily unavailable" before
    # executing a single test (observed at 1193 host processes against a
    # 1024 cap, 2026-07-31). The configured value is the run's ALLOWANCE;
    # the effective ceiling is current usage plus that allowance, clamped
    # to the inherited hard limit so this can only ever tighten, never
    # raise, what the OS already permits.
    allowance = int(lifecycle["rlimit_nproc"])
    _, nproc_hard = resource.getrlimit(resource.RLIMIT_NPROC)
    effective_nproc = _uid_process_count() + allowance
    if nproc_hard != resource.RLIM_INFINITY:
        effective_nproc = min(effective_nproc, nproc_hard)
    limits = [
        (resource.RLIMIT_AS, int(lifecycle["rlimit_address_bytes"])),
        (resource.RLIMIT_NPROC, effective_nproc),
    ]

    def apply() -> None:
        for kind, value in limits:
            resource.setrlimit(kind, (value, value))

    return apply


_PR_SET_NO_NEW_PRIVS = 38


def _run_user_preexec(run_user: dict[str, object], lifecycle: dict[str, int | float]):
    """Drop to ``run_user`` between fork and exec; a failure makes Popen refuse the launch."""
    limits = _rlimit_preexec(lifecycle)
    checked = _machine_cell_run_user({"run_user": run_user})
    if checked is None:
        raise ValueError("verification run user required")
    uid, gid = int(checked["uid"]), int(checked["gid"])

    def apply() -> None:
        limits()
        os.setgroups([])
        os.setgid(gid)
        os.setuid(uid)
        if (os.getuid(), os.geteuid(), os.getgid(), os.getegid(), os.getgroups()) != (uid, uid, gid, gid, []):
            raise OSError("verification run user not applied")
        if ctypes.CDLL(None, use_errno=True).prctl(_PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0:
            raise OSError(ctypes.get_errno(), "PR_SET_NO_NEW_PRIVS refused")

    return apply


def _grant_scratch(scratch: Path, run_user: dict[str, object] | None) -> None:
    """Hand the private scratch tree to the run user; a no-op without one."""
    if run_user is None:
        return
    uid, gid = int(run_user["uid"]), int(run_user["gid"])
    for path in (scratch, *(Path(directory) / name for directory, names, files
                            in os.walk(scratch, followlinks=False) for name in (*names, *files))):
        os.lchown(path, uid, gid)


def _popen_contained(argv, *, cwd, env, stdout, stderr, run_user, lifecycle) -> subprocess.Popen:
    """Launch in a private session with limits, dropping to ``run_user`` when one is set."""
    try:
        return subprocess.Popen(
            argv, cwd=cwd, env=env, shell=False, stdout=stdout, stderr=stderr, start_new_session=True,
            preexec_fn=_rlimit_preexec(lifecycle) if run_user is None else _run_user_preexec(run_user, lifecycle))
    except subprocess.SubprocessError as exc:
        # The privilege drop or a limit refused: the command never ran.
        raise OSError(f"verification launch refused: {exc}") from exc


def _run_contained_process(
    argv: list[str], *, cwd: Path, env: dict[str, str], timeout: float,
    stdout_path: Path | None = None, stderr_path: Path | None = None,
    lifecycle: dict[str, int | float] | None = None,
    run_user: dict[str, object] | None = None,
) -> _ContainedProcessResult:
    """Run with bounded capture and no elapsed-time failure verdict."""
    lifecycle = lifecycle or _verification_lifecycle_policy()
    limit = int(lifecycle["capture_limit_bytes"])
    temporary: tempfile.TemporaryDirectory[str] | None = None
    if stdout_path is None or stderr_path is None:
        temporary = tempfile.TemporaryDirectory(prefix="agentos-verify-capture-")
        capture_root = Path(temporary.name)
        stdout_path = stdout_path or capture_root / "stdout"
        stderr_path = stderr_path or capture_root / "stderr"
    stdout_capture = _CappedCapture(stdout_path, limit=limit)
    stderr_capture = _CappedCapture(stderr_path, limit=limit)
    try:
        process = _popen_contained(
            argv, cwd=cwd, env=env, stdout=stdout_capture.write_fd, stderr=stderr_capture.write_fd,
            run_user=run_user, lifecycle=lifecycle,
        )
    except BaseException:
        stdout_capture.close_parent_writer()
        stderr_capture.close_parent_writer()
        stdout_capture.finish()
        stderr_capture.finish()
        if temporary is not None:
            temporary.cleanup()
        raise
    stdout_capture.close_parent_writer()
    stderr_capture.close_parent_writer()
    stdout_capture.start()
    stderr_capture.start()
    # ``timeout`` remains a receipt/expected-duration compatibility field.
    # Duration is observed by the mission watchdog; it never kills this work.
    from .fly_verify import _wait_contained_process
    descendants_reaped, reap_forced = _wait_contained_process(process, run_user)
    timed_out = False
    capture_reap_timeout = float(lifecycle["post_kill_reap_seconds"])
    stdout_capture.finish(timeout=capture_reap_timeout)
    stderr_capture.finish(timeout=capture_reap_timeout)
    stdout = stdout_path.read_bytes()
    stderr = stderr_path.read_bytes()
    result = _ContainedProcessResult(
        int(process.returncode),
        stdout, stderr, timed_out,
        stdout_capture.truncated, stderr_capture.truncated,
        descendants_reaped, reap_forced,
        dict(run_user) if run_user is not None else None,
    )
    if temporary is not None:
        temporary.cleanup()
    return result


def _observation_seam_trace(
    sink_path: Path, *, lane: str, child_environment: dict[str, str],
) -> dict[str, object] | None:
    if child_environment.get(SINK_ENV) != sink_path.as_posix():
        return None
    collected = collect_sink(sink_path)
    return lane_trace_payload(
        lane=lane,
        events=collected.events,
        truncated=collected.truncated,
        omitted_count=collected.omitted_count,
        malformed_count=collected.malformed_count,
    )


def _seatbelt_wrapper_refused(
    containment: dict, *, inherited: bool, exit_code: int, stderr: bytes,
) -> bool:
    """True when sandbox-exec itself failed to apply, so no child ran."""
    return (
        containment["provider"] == "seatbelt" and not inherited
        and exit_code == 71 and b"sandbox_apply" in stderr
    )


def _verification_outcome(
    child_exit_status: int | None, exit_code: int, timed_out: bool,
) -> str:
    if child_exit_status is None:
        return "infrastructure"
    return "pass" if child_exit_status == exit_code == 0 and not timed_out else "fail"


@dataclass(frozen=True)
class VerificationObservation:
    argv: tuple[str, ...]
    exit_code: int
    duration_ms: int
    timed_out: bool
    stdout_path: str
    stderr_path: str
    stdout_tail: str
    stderr_tail: str
    base_commit: str
    head_commit: str
    manifest_digest: str
    manifest: dict[str, object]
    containment: dict[str, object]
    receipt: dict[str, object]
    seam_trace: dict[str, object] | None = None
    outcome: str | None = None
    child_exit_status: int | None = None

    @property
    def ok(self) -> bool:
        if self.outcome is not None:
            return self.outcome == "pass"
        return self.exit_code == 0 and not self.timed_out

    def to_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "argv": list(self.argv),
            "exit_code": self.exit_code,
            "outcome": self.outcome,
            "child_exit_status": self.child_exit_status,
            "duration_ms": self.duration_ms,
            "timed_out": self.timed_out,
            "stdout_path": self.stdout_path,
            "stderr_path": self.stderr_path,
            "stdout_tail": self.stdout_tail,
            "stderr_tail": self.stderr_tail,
            "base_commit": self.base_commit,
            "head_commit": self.head_commit,
            "manifest_digest": self.manifest_digest,
            "manifest": self.manifest,
            "containment": self.containment,
            "receipt": self.receipt,
        }
        if self.seam_trace:
            payload["seam_trace"] = dict(self.seam_trace)
        return payload


def _require_unreadable_roots(containment,roots,*,inherited):
    if not roots:return
    if inherited or containment['provider']!='seatbelt':
        raise OSError('private acceptance requires an independent Seatbelt boundary')
    for private in roots:
        private=private.resolve()
        if (any(private.is_relative_to(Path(root).resolve()) for root in containment['read_roots'])
                or any(Path(path).resolve().is_relative_to(private) for path in containment['read_literals'])):
            raise OSError('verification profile would expose private acceptance data')


class VerificationRunner:
    def __init__(self, *, output_root: Path, run_user: dict[str, object] | None = None) -> None:
        output_root.mkdir(parents=True, exist_ok=True)
        self.output_root = output_root.resolve(strict=True)
        # Set only by a privileged trusted parent on a machine cell: every
        # command launches as this identity while this runner stays trusted.
        self.run_user = dict(run_user) if run_user is not None else None

    def run(
        self, *, argv: list[str], cwd: Path, base_commit: str,
        head_commit: str, manifest_digest: str, manifest: dict[str, object],
        timeout_seconds: float = 600, network: bool = False,
        extra_read_roots: tuple[Path, ...] = (),
        destinations: list[str] | None = None,
        tracked_ref_names: tuple[str, ...] = (),
        forbidden_read_roots: tuple[Path, ...] = (),
    ) -> VerificationObservation:
        cwd = cwd.resolve()
        if not argv or not isinstance(argv[0], str):
            raise ValueError("verification argv must contain a command")
        identifier = (
            hashlib.sha256("\0".join(argv).encode()).hexdigest()[:12]
            + "-" + secrets.token_hex(8)
        )
        scratch = self.output_root / f"scratch-{identifier}"
        scratch.mkdir(parents=True, exist_ok=False, mode=0o700)
        # AGENTOS_STATE_ROOT points here; a test that builds under it (mkdtemp
        # with dir=) must not find the path missing (mission 01M2P4G8DVPW, 2026-09-16).
        for name in ("cache", "state"):
            (scratch / name).mkdir(exist_ok=True)
        sink_path = scratch / "seam-trace.jsonl"
        os.close(os.open(sink_path, os.O_CREAT | os.O_WRONLY | os.O_EXCL, 0o600))
        stdout_path = self.output_root / f"verify-{identifier}.stdout"
        stderr_path = self.output_root / f"verify-{identifier}.stderr"
        lifecycle = _verification_lifecycle_policy()
        tool_cache_swept: list[str] = []
        original_git_state: dict[str, object] | None = None
        try:
            tool_cache_swept = sweep_tool_cache_droppings(cwd)
            _reject_worktree_hardlink_aliases(cwd)
            _reject_git_metadata_hardlink_aliases(
                cwd, writable_roots=(cwd, scratch),
            )
            original_clean = _worktree_clean(cwd)
            original_git_state = _git_reference_state(
                cwd, tracked_ref_names=tracked_ref_names,
            )
            original_git_identity = _hash_json(original_git_state)
            original_candidate_identity = _tracked_worktree_identity(
                cwd, head_commit,
            )
            identity_error = ""
        except OSError as exc:
            original_git_identity = "unavailable"
            original_candidate_identity = "unavailable"
            original_clean = False
            identity_error = (
                f"cannot bind original candidate identity: {exc}"
            )
        profile, containment = _containment_profile(
            worktree=cwd, scratch=scratch, network=network,
            extra_read_roots=extra_read_roots, destinations=destinations,
        )
        profile_compile_error = ""
        if containment["provider"] == "seatbelt":
            try:
                _compile_seatbelt_profile(profile)
                _require_host_seatbelt_compile(
                    profile, label="verification profile",
                )
                _validate_seatbelt_profile_matrix(cwd, scratch)
            except ProfileCompilationError as exc:
                profile_compile_error = str(exc)
        if containment["provider"] != MACHINE_CELL_PROVIDER:
            containment["seatbelt_profile_matrix_cases"] = (
                SEATBELT_PROFILE_MATRIX_LABELS
            )
        containment["lifecycle"] = lifecycle
        profile_path = self.output_root / f"verify-{identifier}.sbpl"
        if containment["provider"] == "seatbelt":
            profile_path.write_text(profile, encoding="utf-8")
            containment["profile_path"] = profile_path.resolve().as_posix()
        started = time.monotonic()
        runtime_before: dict[str, object] = {}
        runtime_after: dict[str, object] = {}
        child_environment: dict[str, str] = {}
        python_user_base: str | None = None
        dependency_roots: tuple[Path, ...] = ()
        runtime_read_roots: tuple[Path, ...] = ()
        runtime_read_literals: tuple[Path, ...] = ()
        uv_environment: dict[str, str] = {}
        uses_xcode = False
        stdout_truncated = False
        stderr_truncated = False
        descendant_survivors_reaped = 0
        reap_forced = False
        dependency_copy = None
        command_cwd = cwd
        child_exit_status = None
        if profile_compile_error:
            exit_code, stdout, stderr, timed_out = (
                126, b"",
                ("verification profile compilation failed: "
                 + profile_compile_error).encode(), False,
            )
        elif identity_error:
            exit_code, stdout, stderr, timed_out = (
                126, b"", identity_error.encode(), False,
            )
        elif (containment["provider"] == "seatbelt"
                and _legacy_verification_containment()):
            # A candidate changing its own verifier is still checked by the
            # already-running prior verifier. That outer profile cannot read
            # the resolved fixed-PATH closure needed to attest a nested
            # sandbox. Refuse the nested launch with sandbox-exec's stable
            # setup signature; the uncontained deploy gate runs the full proof
            # under CONTAINMENT_PROFILE_VERSION.
            exit_code, stdout, stderr, timed_out = (
                71,
                b"",
                b"sandbox-exec: sandbox_apply: Operation not permitted "
                b"(outer verification profile predates supervisor-tree-v1)",
                False,
            )
        elif not containment["available"]:
            exit_code, stdout, stderr, timed_out = (
                126,
                b"",
                (
                    "verification containment unavailable; refusing to run "
                    "candidate-controlled code without an OS-enforced boundary"
                ).encode(),
                False,
            )
        else:
            try:
                from . import sandbox as dependency_verification
                history_copy = _isolate_verification_history(cwd, scratch, base_commit, network)
                uv_environment, uv_roots = _uv_dependency_context(
                    cwd, scratch, network=network, seed_cache=True,
                )
                dependency_copy = dependency_verification.prepare(
                    argv, history_copy['root'], scratch, self.output_root.parent,
                    network=network, tool_path=_child_path(),
                    contained=containment['provider'] == MACHINE_CELL_PROVIDER, destinations=destinations,
                    run_user=self.run_user, timeout_seconds=timeout_seconds)
                command_cwd = dependency_copy['root'] if dependency_copy else history_copy['root']
                executable = _resolve_executable(argv[0], cwd)
                python_user_base, dependency_roots = _command_dependencies(
                    executable, cwd)
                dependency_roots = tuple(dict.fromkeys((
                    *dependency_roots, *_host_python_runtime_dependency(),
                )))
                (
                    runtime_files, runtime_read_roots, runtime_read_literals,
                ) = _loadable_runtime_resources(dependency_roots)
                (
                    developer_files, developer_read_roots,
                    developer_read_literals,
                ) = _nested_developer_tool_resources()
                dependency_roots = tuple(dict.fromkeys(
                    (*dependency_roots, *runtime_files, *developer_files)
                ))
                (
                    runtime_files, runtime_read_roots, runtime_read_literals,
                ) = _loadable_runtime_resources(dependency_roots)
                dependency_roots = tuple(dict.fromkeys(
                    (*dependency_roots, *runtime_files)
                ))
                runtime_read_roots = tuple(dict.fromkeys(
                    (*runtime_read_roots, *developer_read_roots)
                ))
                runtime_read_literals = tuple(dict.fromkeys(
                    (*runtime_read_literals, *developer_read_literals)
                ))
                if dependency_copy:
                    uv_environment.update(dependency_copy['environment'])
                dependency_roots = tuple(dict.fromkeys(
                    (*dependency_roots, *uv_roots)
                ))
                uses_xcode, runtime_extra_read_roots = _verification_xcode_context(
                    executable, argv,
                )
                if (dependency_copy or dependency_roots or extra_read_roots
                        or runtime_extra_read_roots):
                    profile, containment = _containment_profile(
                        worktree=cwd, scratch=scratch, network=network,
                        dependency_roots=dependency_roots,
                        extra_read_roots=tuple(dict.fromkeys((
                            *extra_read_roots, *runtime_extra_read_roots,
                        ))),
                        runtime_read_roots=runtime_read_roots,
                        runtime_read_literals=runtime_read_literals,
                        destinations=destinations,
                    )
                    profile = dependency_verification.attach(profile, containment, dependency_copy)
                    if containment["provider"] == "seatbelt":
                        _compile_seatbelt_profile(profile)
                        _require_host_seatbelt_compile(
                            profile,
                            label="dependency-augmented verification profile",
                        )
                        profile_path.write_text(profile, encoding="utf-8")
                        containment["profile_path"] = profile_path.resolve().as_posix()
                    containment["dependency_read_roots"] = [
                        path.as_posix() for path in dependency_roots
                    ]
                if containment["provider"] != MACHINE_CELL_PROVIDER:
                    containment["seatbelt_profile_matrix_cases"] = (
                        SEATBELT_PROFILE_MATRIX_LABELS)
                containment["lifecycle"] = lifecycle
                containment["history_seal"] = history_copy['seal']
                containment["python_user_base"] = python_user_base
                containment["target_identity"] = _executable_identity(executable)
                if containment["provider"] == "seatbelt":
                    wrapper = _configured_wrapper("seatbelt")
                    containment["wrapper_identity"] = _executable_identity(
                        wrapper,
                    )
                else:
                    containment["wrapper_identity"] = None
                runtime_before = _runtime_identity(
                    executable, dependency_roots, xcode=uses_xcode)
                # sandbox_apply cannot nest. When this runner already
                # executes inside a matching supervisor-tree profile
                # (a verification suite driving the service end-to-end),
                # the OUTER profile is the enforced boundary: run the
                # child directly and record the inheritance — write
                # containment relative to the outer scratch is what the
                # OS actually enforces here.
                nested_inherited = (
                    containment["provider"] == "seatbelt"
                    and
                    os.environ.get(CONTAINMENT_MARKER_ENV) == "1"
                    and os.environ.get(CONTAINMENT_PROFILE_ENV)
                    == CONTAINMENT_PROFILE_VERSION
                )
                _require_unreadable_roots(containment,forbidden_read_roots,inherited=nested_inherited)
                if (nested_inherited
                        or containment["provider"] == MACHINE_CELL_PROVIDER):
                    launch_argv = [executable, *argv[1:]]
                    if nested_inherited:
                        containment["inherited"] = True
                        containment["candidate_filesystem"] = (
                            "inherited-outer-write-containment")
                else:
                    launch_argv = [
                        wrapper, "-f", profile_path.as_posix(),
                        executable, *argv[1:],
                    ]
                launch_policy = (_machine_cell_launch_policy(
                    executable=executable, argv=list(argv), cwd=cwd, run_user=self.run_user,
                    target_identity=containment["target_identity"],
                ) if containment["provider"] == MACHINE_CELL_PROVIDER else _seatbelt_launch_policy(
                    wrapper=containment["wrapper_identity"], executable=executable, argv=list(argv),
                    containment=containment, command_cwd=command_cwd, profile_path=profile_path,
                    profile=profile, network=network, destinations=destinations))
                containment["launch_policy"] = launch_policy
                containment["profile_digest"] = _policy_digest(launch_policy)
                child_environment = _child_env(
                    scratch, python_user_base=python_user_base,
                    additions={**uv_environment, SINK_ENV: sink_path.as_posix(),
                               **_machine_cell_child_env(containment["provider"])},
                    developer_directory=(
                        _selected_developer_directory()
                        if uses_xcode else _nested_developer_directory()
                    ),
                    worktree=command_cwd,
                )
                if not dependency_copy:
                    _grant_scratch(scratch, self.run_user)
                process_result = _run_contained_process(
                    launch_argv, cwd=command_cwd,
                    env=child_environment,
                    timeout=timeout_seconds,
                    stdout_path=stdout_path, stderr_path=stderr_path,
                    lifecycle=lifecycle, run_user=self.run_user,
                )
                containment["run_user"] = process_result.run_user
                exit_code, stdout, stderr, timed_out = process_result[:4]
                stdout_truncated = process_result.stdout_truncated
                stderr_truncated = process_result.stderr_truncated
                descendant_survivors_reaped = (
                    process_result.descendant_survivors_reaped
                )
                reap_forced = process_result.reap_forced
                if not _seatbelt_wrapper_refused(
                        containment, inherited=nested_inherited,
                        exit_code=exit_code, stderr=stderr):
                    child_exit_status = exit_code
                    containment["applied"] = True
                dependency_verification.check(dependency_copy)
                dependency_verification.check(history_copy)
            except ProfileCompilationError as exc:
                exit_code, stdout, stderr, timed_out = (
                    126, b"", f"verification profile compilation failed: {exc}".encode(), False)
            except (OSError, ValueError) as exc:
                exit_code, stdout, stderr, timed_out = (
                    127, b"", f"cannot resolve or attest {argv[0]}: {exc}".encode(), False)
            finally:
                _drop_cell_history(containment, scratch)
        if runtime_before:
            unreadable: OSError | None = None
            try:
                runtime_after = _runtime_identity(
                    executable, dependency_roots, xcode=uses_xcode)
            except OSError as exc:
                runtime_after, unreadable = {}, exc
            if runtime_after != runtime_before:
                exit_code, timed_out = 126, False
                stderr += (b"\n" if stderr else b"") + _runtime_change_message(
                    runtime_before, runtime_after, unreadable)
        current_git_state: dict[str, object] | None = None
        try:
            post_swept = sweep_tool_cache_droppings(cwd)
            if post_swept:
                tool_cache_swept = sorted({*tool_cache_swept, *post_swept})
            _reject_worktree_hardlink_aliases(cwd)
            _reject_git_metadata_hardlink_aliases(
                cwd, writable_roots=(cwd, scratch),
            )
            current_clean = _worktree_clean(cwd)
            current_git_state = _git_reference_state(
                cwd, tracked_ref_names=tracked_ref_names,
            )
            current_git_identity = _hash_json(current_git_state)
            current_candidate_identity = _tracked_worktree_identity(
                cwd, head_commit,
            )
            post_identity_error = ""
        except OSError as exc:
            current_git_identity = "unavailable"
            current_candidate_identity = "unavailable"
            current_clean = False
            post_identity_error = (
                f"cannot validate candidate identity: {exc}"
            )
        identity_unchanged = (
            not identity_error
            and not post_identity_error
            and current_git_identity == original_git_identity
            and current_candidate_identity == original_candidate_identity
        )
        containment["git_metadata_identity"] = original_git_identity
        containment["git_metadata_unchanged"] = (
            current_git_identity == original_git_identity != "unavailable"
        )
        containment["candidate_identity"] = original_candidate_identity
        containment["candidate_unchanged"] = (
            current_candidate_identity == original_candidate_identity
            != "unavailable"
        )
        if not identity_unchanged:
            exit_code = 126
            timed_out = False
            reference_change = (
                _describe_git_reference_change(
                    original_git_state, current_git_state,
                )
                if (
                    not post_identity_error
                    and original_git_state is not None
                    and current_git_state is not None
                    and current_git_identity != original_git_identity
                )
                else ""
            )
            stderr = (
                stderr
                + (b"\n" if stderr else b"")
                + (
                    post_identity_error
                    or reference_change
                    or "verification changed immutable candidate or Git metadata; "
                    "refusing result"
                ).encode()
            )
        duration_ms = int((time.monotonic() - started) * 1000)
        stdout_truncated = (
            _write_capped_bytes(
                stdout_path, stdout,
                limit=int(lifecycle["capture_limit_bytes"]),
            ) or stdout_truncated
        )
        stderr_truncated = (
            _write_capped_bytes(
                stderr_path, stderr,
                limit=int(lifecycle["capture_limit_bytes"]),
            ) or stderr_truncated
        )
        containment["capture"] = {
            "stdout_truncated": stdout_truncated,
            "stderr_truncated": stderr_truncated,
        }
        # The pre-binding sweep of known tool-cache droppings, receipted with
        # the exact relative paths removed (empty when the worktree was
        # clean). Recorded on the observation so the run's Evidence payload
        # keeps the provenance honest.
        containment["tool_cache_sweep"] = {"removed": tool_cache_swept}
        containment["reap"] = {
            "descendant_survivors_reaped": descendant_survivors_reaped,
            "forced": reap_forced,
        }
        containment["network_denied_destination"] = (
            _extract_denied_destination(stdout, stderr)
            if destinations is not None and (exit_code != 0 or timed_out)
            else None
        )
        try:
            dependencies = list(runtime_after.get("dependencies") or [])
            output_identity = {
                "stdout": _output_identity(
                    stdout_path, evidence_root=self.output_root),
                "stderr": _output_identity(
                    stderr_path, evidence_root=self.output_root),
            }
            binding = {
                "cwd": cwd.as_posix(),
                "argv": list(argv),
                "base_commit": base_commit,
                "head_commit": head_commit,
                "manifest_digest": _generated_manifest_digest(
                    cwd, base_commit, head_commit),
                "tree": _git_value(
                    cwd, "rev-parse", "--verify", f"{head_commit}^{{tree}}"),
                "candidate_before": original_candidate_identity,
                "candidate_after": current_candidate_identity,
                "git_before": original_git_identity,
                "git_after": current_git_identity,
                "git_route": _git_route_identity(cwd),
                "clean_before": original_clean,
                "clean_after": current_clean,
                "platform": _platform_identity(),
                "definition": _definition_identity(cwd, list(argv)),
                "executable": containment.get("target_identity"),
                "dependencies": dependencies,
                "runtime_before": runtime_before,
                "runtime_after": runtime_after,
                "environment": child_environment,
                "network": containment.get("network"),
                "timeout_seconds": float(timeout_seconds),
                "containment": {
                    key: containment.get(key) for key in (
                        "schema", "provider", "applied",
                        "candidate_filesystem", "network",
                        "network_approved", "profile_digest",
                        "profile_path",
                        "python_user_base",
                        "read_roots", "read_literals", "write_roots",
                        "git_metadata_roots", "worktree_root",
                        "scratch_root", "git_metadata",
                        "git_metadata_unchanged", "candidate_unchanged",
                        "target_identity", "wrapper_identity",
                        "launch_policy", "lifecycle",
                    )
                } | ({
                    "os_enforced": containment.get("os_enforced"),
                    "boundary": containment.get("boundary"),
                    "run_user": containment.get("run_user"),
                } if containment.get("provider") == MACHINE_CELL_PROVIDER else {})
                | (
                    {"inherited": True}
                    if containment.get("inherited") is True else {}
                ),
            }
            compact_binding = _compact_verification_binding(
                binding, uses_xcode=uses_xcode,
            )
            receipt = {
                "schema": VERIFICATION_RECEIPT_SCHEMA,
                "binding": compact_binding,
                "binding_digest": _receipt_digest(compact_binding),
                "result": {
                    "passed": exit_code == 0 and not timed_out,
                    "exit_code": exit_code, "timed_out": timed_out,
                    "duration_ms": duration_ms,
                    "stdout_truncated": stdout_truncated,
                    "stderr_truncated": stderr_truncated,
                    "descendant_survivors_reaped":
                        descendant_survivors_reaped,
                    "reap_forced": reap_forced,
                    "output_digest": _receipt_digest(output_identity),
                },
                "output": output_identity,
            }
        except (OSError, RuntimeError, TypeError, ValueError) as exc:
            receipt = {
                "schema": VERIFICATION_RECEIPT_SCHEMA,
                "binding": {},
                "binding_digest": "unavailable",
                "result": {
                    "passed": False, "exit_code": 126, "timed_out": False,
                    "duration_ms": duration_ms,
                    "stdout_truncated": stdout_truncated,
                    "stderr_truncated": stderr_truncated,
                    "descendant_survivors_reaped":
                        descendant_survivors_reaped,
                    "reap_forced": reap_forced,
                    "output_digest": "unavailable",
                    "receipt_error": str(exc)[:300],
                },
                "output": {},
            }
        return VerificationObservation(
            argv=tuple(argv),
            exit_code=exit_code,
            outcome=_verification_outcome(child_exit_status, exit_code, timed_out),
            child_exit_status=child_exit_status,
            duration_ms=duration_ms,
            timed_out=timed_out,
            stdout_path=stdout_path.as_posix(),
            stderr_path=stderr_path.as_posix(),
            stdout_tail=stdout_path.read_bytes()[-MAX_TAIL_BYTES:].decode(
                "utf-8", errors="replace"),
            stderr_tail=stderr_path.read_bytes()[-MAX_TAIL_BYTES:].decode(
                "utf-8", errors="replace"),
            base_commit=base_commit,
            head_commit=head_commit,
            manifest_digest=manifest_digest,
            manifest=manifest,
            containment=containment,
            receipt=receipt,
            seam_trace=_observation_seam_trace(
                sink_path, lane=identifier,
                child_environment=child_environment,
            ),
        )
