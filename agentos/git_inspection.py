"""Shared fail-closed contract for read-only Git inspection of a candidate.

Every Git observation that feeds candidate verification, review admission, or
delivery admission goes through this module. The rule it exists to enforce is
narrow and absolute: an inspection that did not demonstrably succeed is never
allowed to look like an observation. A failed `git diff` is not an empty diff, a
failed `git status` is not a clean worktree, and a truncated numstat is not a
small change.

Concretely, every observation must clear three checks before its output is used:

1. **Successful exit status** — only explicitly allowed return codes pass.
2. **Acceptable stderr** — a read-only observation that writes to stderr is
   treated as degraded, because Git warns there when it cannot see everything.
3. **Strict complete-output parsing** — records are NUL-delimited and parsed
   whole. A malformed record fails the observation instead of being skipped, and
   a partial count is never rounded up into a total.

Elapsed time is observation only. The enclosing mission watchdog reports a
long-running inspection without killing it or changing the candidate verdict.

Failures raise `GitInspectionError`, which carries a stable `code`, the
`operation` and pipeline `stage` that failed, bounded diagnostic `detail`, and a
non-empty `remediation` hint. Callers record it as linked blocking evidence and
stop; they never substitute a default.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import fcntl
import hashlib
import os
from pathlib import Path
import subprocess
import tempfile
import threading

# Deprecated boundary default for out-of-scope callers that still pass
# ``timeout_seconds`` (e.g. chunking). Inspection never applies a deadline;
# remove with those call sites in the rename slice.
DEFAULT_TIMEOUT_SECONDS = 60
MAX_DETAIL_CHARS = 500

GIT_BINARY = Path("/usr/bin/git")


def _developer_git_executable(directory: str) -> Path | None:
    """Qualify the selected developer Git against the filesystem on every call."""
    root = Path(directory)
    if not root.is_absolute():
        return None
    try:
        root = root.resolve(strict=True)
        candidate = (root / "usr/bin/git").resolve(strict=True)
        if (candidate.is_relative_to(root) and candidate.is_file()
                and os.access(candidate, os.X_OK)):
            return candidate
    except (OSError, RuntimeError):
        pass
    return None


def trusted_git_executable(
    developer_directory: Path | str | None = None,
) -> Path:
    """Use only Git inside the selected developer directory, or the OS shim."""
    directories = (
        (str(developer_directory),) if developer_directory is not None else
        (os.environ.get("DEVELOPER_DIR", ""), "/Library/Developer/CommandLineTools")
    )
    for directory in directories:
        candidate = _developer_git_executable(directory)
        if candidate is not None:
            return candidate
    return GIT_BINARY

# Hardened environment and config for every candidate inspection. The candidate
# worktree is agent-written, so repository-controlled configuration must not be
# able to run code or reach the network during a read-only observation.
READ_ONLY_ENV = {
    "PATH": "/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin",
    "LC_ALL": "C",
    # Avoid platform fallback warnings in minimal sandbox environments.
    "TMPDIR": "/tmp",
    "GIT_ATTR_NOSYSTEM": "1",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_OPTIONAL_LOCKS": "0",
    "GIT_TERMINAL_PROMPT": "0",
    "GIT_NO_REPLACE_OBJECTS": "1",
    "HOME": "/nonexistent",
    "XDG_CONFIG_HOME": "/nonexistent",
    # DEVELOPER_DIR keeps nested /usr/bin/git shims on the receipt-bound
    # toolchain selection; sandboxed verification denies the Xcode.app
    # fallback that the bare xcode-select default would trigger.
    **({"DEVELOPER_DIR": os.environ["DEVELOPER_DIR"]}
       if os.environ.get("DEVELOPER_DIR") else {}),
}
READ_ONLY_CONFIG = (
    # Background maintenance is a correctness hazard, not a tuning
    # knob: `git gc --auto` forks a DETACHED process that writes
    # inside .git after the foreground command returns. That races
    # the before/after Git identity binding a verification run
    # depends on, and it raced a test's own temp-dir teardown into
    # "Errno 66 Directory not empty: .../repo/.git" (captured from a
    # real six-shard gate failure, 2026-07-31).
    "-c", "gc.auto=0", "-c", "maintenance.auto=0",
    "-c", "core.hooksPath=/dev/null",
    "-c", "core.fsmonitor=false",
    "-c", "core.attributesfile=/dev/null",
    "-c", "protocol.allow=never",
    "-c", "submodule.recurse=false",
)
# The post-push handoff admits exactly one local transport: the absolute path
# of the repository that just completed the push.  Every other protocol stays
# disabled, so advancing the managed clone cannot turn into a second remote
# observation or push.
LOCAL_HANDOFF_CONFIG = (
    *READ_ONLY_CONFIG,
    "-c", "protocol.file.allow=always",
)
# Signing runs the tree's gpg.program (or ssh-keygen) on every commit and tag.
_SIGNING_DISABLED = (
    "-c", "commit.gpgSign=false", "-c", "tag.gpgSign=false",
)
# Disable external diff drivers with the `--no-ext-diff` FLAG, never with a
# `-c diff.external=` override: an empty override makes Git try to execute the
# empty string and die with "external diff died: cannot run", which turns a
# perfectly readable candidate into an inspection failure. Every diff
# invocation in this codebase passes this flag instead.
#
NO_EXTERNAL_DIFF = "--no-ext-diff"

# Stable failure codes. These are contract surface: they appear in Event
# payloads, mission blocking reasons, and operator tooling, so they change only
# with the documentation in docs/CHANGED_FILE_MANIFEST.md.
# ``git.timeout`` is retired: core inspection never imposed a deadline and no
# longer maps any exception to that code.
LAUNCH_FAILED = "git.launch_failed"
COMMAND_FAILED = "git.command_failed"
STDERR_NOT_EMPTY = "git.stderr_not_empty"
EXECUTABLE_MISSING = "git.executable_missing"
INVALID_REVISION = "git.invalid_revision"
INVALID_OBJECT_ID = "git.invalid_object_id"
MISSING_OBJECT = "git.missing_object"
MALFORMED_OUTPUT = "git.malformed_output"
OUTPUT_NOT_UTF8 = "git.output_not_utf8"
INCOMPLETE_OBSERVATION = "git.incomplete_observation"
UNREADABLE_CANDIDATE_FILE = "git.unreadable_candidate_file"

CANONICAL_CHECKOUT_DIRTY = "repository.canonical_checkout_dirty"
CANONICAL_CHECKOUT_DIVERGED = "repository.submission_base_diverged"
CANONICAL_CHECKOUT_UNVERIFIABLE = "repository.canonical_checkout_unverifiable"

_REFRESH_THREAD_LOCKS: dict[str, threading.Lock] = {}
_REFRESH_THREAD_LOCKS_GUARD = threading.Lock()

_REMEDIATION: dict[str, str] = {
    LAUNCH_FAILED: (
        "Git could not be started. Confirm /usr/bin/git exists and is "
        "executable on the host, then retry the pipeline for this run."
    ),
    COMMAND_FAILED: (
        "Git exited non-zero. Read the recorded stderr detail, repair the "
        "candidate worktree or repository, then retry the pipeline for this "
        "run."
    ),
    STDERR_NOT_EMPTY: (
        "Git warned while reporting success, so the observation may be "
        "incomplete. Read the recorded stderr detail, resolve the warning, "
        "then retry the pipeline for this run."
    ),
    EXECUTABLE_MISSING: (
        "The pinned Git binary is absent. Install Git at /usr/bin/git on the "
        "host, then retry the pipeline for this run."
    ),
    INVALID_REVISION: (
        "The revision requested is not a usable commit name. Confirm the "
        "mission's approved base commit and the candidate head, then retry "
        "the pipeline for this run."
    ),
    INVALID_OBJECT_ID: (
        "Git returned an object name that is not a full hexadecimal object "
        "ID. Confirm the repository is not corrupt with `git fsck`, then "
        "retry the pipeline for this run."
    ),
    MISSING_OBJECT: (
        "Git cannot find an object the candidate needs. Confirm the worktree "
        "still shares the repository's object store and run `git fsck`, then "
        "start a new run if the object cannot be restored."
    ),
    MALFORMED_OUTPUT: (
        "Git output did not match its documented record format, so the "
        "candidate cannot be described unambiguously. Confirm no diff or "
        "pager wrapper is configured, then retry the pipeline for this run."
    ),
    OUTPUT_NOT_UTF8: (
        "Git emitted output that is not valid UTF-8 where text was required. "
        "Confirm path encodings in the candidate, then start a new run."
    ),
    INCOMPLETE_OBSERVATION: (
        "Git reported fewer records than the candidate requires, so the "
        "observation is partial. Retry the pipeline for this run; if it "
        "repeats, start a new run from a clean worktree."
    ),
    UNREADABLE_CANDIDATE_FILE: (
        "A file in the candidate worktree could not be read, so its size "
        "cannot be counted. Fix the file's permissions or remove it, then "
        "retry the pipeline for this run."
    ),
}

# Every code must yield actionable text; an unmapped code still gets a hint.
_FALLBACK_REMEDIATION = (
    "Inspect the candidate worktree by hand, resolve the Git inspection "
    "failure, then retry the pipeline for this run."
)


def remediation_for(code: str) -> str:
    """Return the non-empty remediation hint bound to a stable failure code."""
    return _REMEDIATION.get(code) or _FALLBACK_REMEDIATION


def bounded(value: object) -> str:
    """Collapse whitespace and cap diagnostic text so evidence stays small."""
    return " ".join(str(value).split())[:MAX_DETAIL_CHARS]


class GitInspectionError(RuntimeError):
    """A Git observation that cannot be trusted as a complete observation."""

    def __init__(
        self, code: str, *, operation: str = "git", stage: str = "unspecified",
        detail: object = "", remediation: str | None = None,
    ) -> None:
        self.code = code
        self.operation = operation
        self.stage = stage
        self.detail = bounded(detail)
        self.remediation = remediation or remediation_for(code)
        super().__init__(code if not self.detail else f"{code}: {self.detail}")

    def to_evidence(self) -> dict[str, str]:
        """The linked-evidence payload appended to the graph on failure."""
        return {
            "code": self.code,
            "operation": self.operation,
            "stage": self.stage,
            "detail": self.detail,
            "remediation": self.remediation,
        }

    def blocking_reason(self, prefix: str) -> str:
        """One operator-facing line carrying the code and how to act on it."""
        detail = f" ({self.detail})" if self.detail else ""
        return f"{prefix}: {self.code}{detail} — {self.remediation}"[:400]


@dataclass(frozen=True)
class NumstatObservation:
    """A complete `git diff --numstat -z` observation of one candidate."""

    lines_added: int
    lines_removed: int
    paths: tuple[str, ...]
    binary_paths: tuple[str, ...]


@dataclass(frozen=True)
class CanonicalCheckoutRefresh:
    """The exact local ref movement applied to one canonical checkout."""

    from_commit: str
    to_commit: str


class CanonicalCheckoutRefreshError(RuntimeError):
    """A canonical checkout state that cannot be refreshed safely."""

    def __init__(self, code: str, detail: str) -> None:
        self.code = code
        self.detail = bounded(detail)
        super().__init__(code if not self.detail else f"{code}: {self.detail}")


@contextmanager
def _canonical_refresh_lock(root: Path):
    """Serialize refreshes across both threads and serve processes."""
    identity = root.as_posix()
    with _REFRESH_THREAD_LOCKS_GUARD:
        thread_lock = _REFRESH_THREAD_LOCKS.setdefault(
            identity, threading.Lock())
    digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()
    lock_path = Path(tempfile.gettempdir()) / f"agentos-refresh-{digest}.lock"
    with thread_lock, lock_path.open("a+b") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def refresh_canonical_checkout(
    root: Path | str,
) -> CanonicalCheckoutRefresh | None:
    """Fast-forward a clean canonical checkout to local ``origin/main``.

    This operation performs no remote I/O. A missing local ``origin/main`` is
    treated as an unmanaged checkout and left untouched. Every managed state
    that could require mutation is checked under one repository-scoped lock.
    """
    selected = Path(root).expanduser().resolve()
    # Observation retains authority for ordinary invalid/unmanaged roots.
    # The refresh lane engages only when a checkout and local origin/main
    # already exist, so it cannot replace established not-git diagnostics.
    if not (selected / ".git").exists():
        return None

    with _canonical_refresh_lock(selected):
        return _refresh_canonical_checkout_locked(selected)


def _refresh_canonical_checkout_locked(
    selected: Path,
) -> CanonicalCheckoutRefresh | None:
    """Refresh ``selected`` while its canonical-refresh lock is held."""
    operation = "canonical_checkout_refresh"

    def git(*argv: str, stage: str, ok: tuple[int, ...] = (0,)) -> str:
        result = execute(
            list(argv), cwd=selected, operation=operation, stage=stage,
            env=READ_ONLY_ENV, config=READ_ONLY_CONFIG, text=True,
        )
        try:
            return check(
                result, operation=operation, stage=stage,
                ok_returncodes=ok)
        except GitInspectionError as exc:
            raise CanonicalCheckoutRefreshError(
                CANONICAL_CHECKOUT_UNVERIFIABLE,
                f"canonical checkout {selected}: {exc}",
            ) from exc

    origin_result = execute(
        ["rev-parse", "--verify", "origin/main^{commit}"],
        cwd=selected, operation=operation, stage="origin_main",
        env=READ_ONLY_ENV, config=READ_ONLY_CONFIG, text=True,
    )
    if origin_result.returncode != 0:
        return None
    try:
        origin_head = require_object_id(
            check(origin_result, operation=operation, stage="origin_main"),
            operation=operation, stage="origin_main")
    except GitInspectionError as exc:
        raise CanonicalCheckoutRefreshError(
            CANONICAL_CHECKOUT_UNVERIFIABLE,
            f"canonical checkout {selected}: {exc}",
        ) from exc

    raw_status = git(
        "status", "--porcelain=v1", "-z", "--untracked-files=all",
        stage="status")
    try:
        dirty_paths, _ = parse_status_z(
            raw_status, operation=operation, stage="status")
    except GitInspectionError as exc:
        raise CanonicalCheckoutRefreshError(
            CANONICAL_CHECKOUT_UNVERIFIABLE,
            f"canonical checkout {selected}: {exc}",
        ) from exc
    if dirty_paths:
        rendered = ", ".join(repr(path) for path in dirty_paths)
        raise CanonicalCheckoutRefreshError(
            CANONICAL_CHECKOUT_DIRTY,
            f"canonical checkout {selected} is dirty; dirty paths: "
            f"{rendered}; commit or discard those changes before planning",
        )

    local_head = require_object_id(
        git("rev-parse", "--verify", "HEAD^{commit}", stage="head"),
        operation=operation, stage="head")
    if local_head == origin_head:
        return None

    ancestor = execute(
        ["merge-base", "--is-ancestor", local_head, origin_head],
        cwd=selected, operation=operation, stage="ancestry",
        env=READ_ONLY_ENV, config=READ_ONLY_CONFIG, text=True,
    )
    try:
        check(
            ancestor, operation=operation, stage="ancestry",
            ok_returncodes=(0, 1))
    except GitInspectionError as exc:
        raise CanonicalCheckoutRefreshError(
            CANONICAL_CHECKOUT_UNVERIFIABLE,
            f"canonical checkout {selected}: {exc}",
        ) from exc
    if ancestor.returncode != 0:
        raise CanonicalCheckoutRefreshError(
            CANONICAL_CHECKOUT_DIVERGED,
            f"canonical checkout {selected} cannot fast-forward to "
            f"origin/main: checkout HEAD {local_head}, origin/main "
            f"{origin_head}; reconcile the canonical checkout before planning",
        )

    git("merge", "--ff-only", "--quiet", origin_head, stage="fast_forward")
    resulting_head = require_object_id(
        git("rev-parse", "--verify", "HEAD^{commit}", stage="result"),
        operation=operation, stage="result")
    if resulting_head != origin_head:
        raise CanonicalCheckoutRefreshError(
            CANONICAL_CHECKOUT_UNVERIFIABLE,
            f"canonical checkout {selected} fast-forward result was "
            f"{resulting_head}, expected origin/main {origin_head}",
        )
    return CanonicalCheckoutRefresh(local_head, origin_head)


def handoff_pushed_commit(
    push_root: Path | str, pushed_commit: str, *, state_root: Path | str,
) -> CanonicalCheckoutRefresh | None:
    """Transfer one pushed commit locally and refresh its managed clone.

    Registry identity selects the sole linked canonical checkout.  An
    unregistered pushing checkout is a no-op.  The object and local
    ``origin/main`` movement use only the absolute path to ``push_root`` and
    occur under the same lock as the existing checkout fast-forward.
    """
    from .repositories import RepositoryError, RepositoryRegistry

    source = Path(push_root).expanduser().resolve()
    if not (source / ".git").exists():
        return None
    registry = RepositoryRegistry(Path(state_root).expanduser())
    try:
        resolved = Path(registry.canonical_root(source)).expanduser().resolve()
        registered_roots = {
            Path(str(row.get("root") or "")).expanduser().resolve()
            for row in registry.list()
            if row.get("source") == "github"
            and row.get("status") == "linked"
            and row.get("root")
        }
    except RepositoryError as exc:
        if exc.code == "repository.managed_alias_unresolved":
            return None
        raise CanonicalCheckoutRefreshError(
            CANONICAL_CHECKOUT_UNVERIFIABLE,
            f"cannot resolve the registered canonical checkout for "
            f"{source}: {exc}",
        ) from exc
    except OSError as exc:
        raise CanonicalCheckoutRefreshError(
            CANONICAL_CHECKOUT_UNVERIFIABLE,
            f"cannot resolve the registered canonical checkout for "
            f"{source}: {exc}",
        ) from exc
    if resolved not in registered_roots or not (resolved / ".git").exists():
        return None

    operation = "canonical_checkout_handoff"
    try:
        observed = require_object_id(
            capture(
                ["rev-parse", "--verify", f"{pushed_commit}^{{commit}}"],
                cwd=source, operation=operation, stage="pushed_commit",
                env=READ_ONLY_ENV, config=READ_ONLY_CONFIG, text=True,
            ),
            operation=operation, stage="pushed_commit",
        )
    except GitInspectionError as exc:
        raise CanonicalCheckoutRefreshError(
            CANONICAL_CHECKOUT_UNVERIFIABLE,
            f"pushed commit {pushed_commit!r} is not readable from "
            f"{source}: {exc}",
        ) from exc
    if observed != pushed_commit.lower():
        raise CanonicalCheckoutRefreshError(
            CANONICAL_CHECKOUT_UNVERIFIABLE,
            f"pushed commit {pushed_commit!r} resolved to {observed} in "
            f"{source}",
        )

    with _canonical_refresh_lock(resolved):
        transferred = execute(
            ["fetch", "--quiet", "--no-tags", "--no-write-fetch-head",
             "--no-recurse-submodules",
             "--upload-pack=/usr/bin/git-upload-pack", str(source),
             f"+{observed}:refs/remotes/origin/main"],
            cwd=resolved, operation=operation, stage="local_transfer",
            env=READ_ONLY_ENV, config=LOCAL_HANDOFF_CONFIG, text=True,
        )
        try:
            check(
                transferred, operation=operation, stage="local_transfer")
        except GitInspectionError as exc:
            raise CanonicalCheckoutRefreshError(
                CANONICAL_CHECKOUT_UNVERIFIABLE,
                f"could not transfer pushed commit {observed} from "
                f"{source} to canonical checkout {resolved}: {exc}",
            ) from exc
        return _refresh_canonical_checkout_locked(resolved)


def _git_binary(
    git_path: Path | str | None, *, operation: str, stage: str,
) -> Path:
    binary = trusted_git_executable() if git_path is None else Path(git_path)
    if not binary.is_file():
        raise GitInspectionError(
            EXECUTABLE_MISSING, operation=operation, stage=stage,
            detail=binary.as_posix(),
        )
    return binary


def _launch(
    command: list[str], *, cwd: Path | str, operation: str, stage: str,
    env: dict[str, str], text: bool = False, stdin: bytes | None = None,
) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            command, cwd=str(cwd), env=env, input=stdin, capture_output=True,
            check=False, shell=False, text=text,
        )
    except UnicodeDecodeError as exc:
        raise GitInspectionError(
            OUTPUT_NOT_UTF8, operation=operation, stage=stage,
            detail=f"invalid UTF-8 at byte {exc.start}",
        ) from exc
    except OSError as exc:
        raise GitInspectionError(
            LAUNCH_FAILED, operation=operation, stage=stage,
            detail=f"{type(exc).__name__}: {exc}",
        ) from exc


def hardened_config(
    cwd: Path | str, *, env: dict[str, str], git_path: Path | str | None = None,
    config: tuple[str, ...] = READ_ONLY_CONFIG, operation: str = "git",
    stage: str = "config_listing",
) -> tuple[str, ...]:
    """Return ``config`` plus overrides that disarm the tree's own commands.

    ``core.hooksPath`` and ``core.fsmonitor`` are fixed names, but a filter
    driver is named by the tree: ``.gitattributes`` selects ``filter=<name>``
    and the tree's config (directly or through ``include.path``) defines
    ``filter.<name>.clean``, ``.smudge`` and ``.process``. So Git itself lists
    every configuration name it would read in ``cwd``, and each listed driver
    is overridden with empty commands, which Git treats as no filter, and
    ``required=false``, so the disarmed driver is not an error.

    The listing runs with the same binary, environment and ``config`` as the
    command it hardens. A listing that does not fully succeed raises, because
    an unlisted driver would be left armed.
    """
    binary = _git_binary(git_path, operation=operation, stage=stage)
    listing = _launch(
        [binary.as_posix(), *config, "config", "--list", "--includes",
         "--name-only", "-z"],
        cwd=cwd, operation=operation, stage=stage, env=env,
    )
    try:
        names = check(listing, operation=operation, stage=stage)
    except GitInspectionError as exc:
        raise GitInspectionError(
            exc.code, operation=operation, stage=stage,
            detail=f"config listing: {exc.detail}",
        ) from exc
    if isinstance(names, bytes):
        names = os.fsdecode(names)
    drivers: list[str] = []
    for name in (names or "").split("\0"):
        section, _, rest = name.partition(".")
        driver, dot, _variable = rest.rpartition(".")
        if section.lower() != "filter" or not dot or driver in drivers:
            continue
        if "=" in driver:
            # `-c` splits at the first "=", so this driver cannot be disarmed.
            raise GitInspectionError(
                MALFORMED_OUTPUT, operation=operation, stage=stage,
                detail=f"filter driver name {driver!r} contains '='",
                remediation=(
                    "The candidate's Git config defines a filter driver "
                    "whose name contains '=', which cannot be disarmed. "
                    "Remove or rename that driver, then start a new run."
                ),
            )
        drivers.append(driver)
    overrides = tuple(
        option
        for driver in drivers
        for setting in ("clean=", "smudge=", "process=", "required=false")
        for option in ("-c", f"filter.{driver}.{setting}")
    )
    return (*config, *_SIGNING_DISABLED, *overrides)


def execute(
    argv: list[str], *, cwd: Path | str, operation: str, stage: str,
    env: dict[str, str], git_path: Path | str | None = None,
    config: tuple[str, ...] = (), timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    text: bool = False, stdin: bytes | None = None,
) -> subprocess.CompletedProcess:
    """Run one Git command, failing closed if it cannot even start.

    Return-code and stderr policy is deliberately NOT applied here: a few
    callers read a meaningful non-zero code (`show-ref` answers "absent" with
    1). Those callers pass the result to `check`; everything else uses
    `capture`, which applies both.

    ``config`` is hardened for ``cwd`` by `hardened_config` before the
    command runs; when that listing fails, the command never runs.

    ``timeout_seconds`` is accepted only for out-of-scope callers (rename
    slice); it is never applied as a subprocess deadline.
    """
    # Deprecated: discard until out-of-scope callers stop passing it.
    _ = timeout_seconds
    binary = _git_binary(git_path, operation=operation, stage=stage)
    hardened = hardened_config(
        cwd, env=env, git_path=binary, config=config, operation=operation,
        stage=stage)
    return _launch(
        [binary.as_posix(), *hardened, *argv], cwd=cwd, operation=operation,
        stage=stage, env=env, text=text, stdin=stdin,
    )


def check(
    result: subprocess.CompletedProcess, *, operation: str, stage: str,
    ok_returncodes: tuple[int, ...] = (0,), allow_stderr: bool = False,
):
    """Apply exit-status and stderr policy, returning stdout only if both pass.

    A read-only observation that writes to stderr is rejected by default: Git
    warns there precisely when it could not see everything it was asked about,
    and a warning silently folded into a "successful" observation is the exact
    failure this module exists to prevent.
    """
    stderr = _as_text(result.stderr)
    if result.returncode not in ok_returncodes:
        code = MISSING_OBJECT if _mentions_missing_object(stderr) else COMMAND_FAILED
        raise GitInspectionError(
            code, operation=operation, stage=stage,
            detail=f"exit {result.returncode}: {stderr}",
        )
    if stderr.strip() and not allow_stderr:
        raise GitInspectionError(
            STDERR_NOT_EMPTY, operation=operation, stage=stage, detail=stderr,
        )
    return result.stdout


def capture(
    argv: list[str], *, cwd: Path | str, operation: str, stage: str,
    env: dict[str, str], git_path: Path | str | None = None,
    config: tuple[str, ...] = (), timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    text: bool = False, stdin: bytes | None = None,
    ok_returncodes: tuple[int, ...] = (0,), allow_stderr: bool = False,
):
    """Run one Git observation and return stdout only on full success.

    ``timeout_seconds`` is a deprecated boundary parameter for out-of-scope
    callers; see ``execute``.
    """
    result = execute(
        argv, cwd=cwd, operation=operation, stage=stage, env=env,
        git_path=git_path, config=config, timeout_seconds=timeout_seconds,
        text=text, stdin=stdin,
    )
    return check(result, operation=operation, stage=stage,
                 ok_returncodes=ok_returncodes, allow_stderr=allow_stderr)


def require_object_id(value: object, *, operation: str, stage: str) -> str:
    """Accept only a full lowercase-hex SHA-1 or SHA-256 object name."""
    text = value.decode("ascii", "replace") if isinstance(value, bytes) else str(value)
    text = text.strip()
    if len(text) not in (40, 64) or any(c not in "0123456789abcdef" for c in text):
        raise GitInspectionError(
            INVALID_OBJECT_ID, operation=operation, stage=stage,
            detail=bounded(text) or "<empty>",
        )
    return text


def require_revision(value: object, *, operation: str, stage: str) -> str:
    """Reject revision names Git could reinterpret before it is ever invoked."""
    if not isinstance(value, str) or not value or "\0" in value or value.startswith("-"):
        raise GitInspectionError(
            INVALID_REVISION, operation=operation, stage=stage,
            detail=bounded(value) or "<empty>",
        )
    return value


def decode_text(data: bytes, *, operation: str, stage: str) -> str:
    """Decode Git output that must be valid UTF-8, failing closed if it is not."""
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise GitInspectionError(
            OUTPUT_NOT_UTF8, operation=operation, stage=stage,
            detail=f"invalid UTF-8 at byte {exc.start}",
        ) from exc


def parse_numstat_z(
    data: bytes, *, operation: str, stage: str,
) -> NumstatObservation:
    """Parse a complete NUL-delimited numstat observation, or fail.

    `git diff --numstat -z` emits `added\\tremoved\\tpath\\0` for ordinary
    records and `added\\tremoved\\t\\0old\\0new\\0` for renames and copies.
    Binary records carry `-` in both count fields. Any record that does not
    match fails the whole observation: a skipped record would silently
    understate the candidate's size, which is what the envelope checks measure.
    """
    if data and not data.endswith(b"\0"):
        raise GitInspectionError(
            MALFORMED_OUTPUT, operation=operation, stage=stage,
            detail="numstat output is not NUL-terminated",
        )
    tokens = data[:-1].split(b"\0") if data else []
    added = removed = 0
    paths: list[str] = []
    binary_paths: list[str] = []
    index = 0
    while index < len(tokens):
        record = tokens[index]
        index += 1
        fields = record.split(b"\t", 2)
        if len(fields) != 3:
            raise GitInspectionError(
                MALFORMED_OUTPUT, operation=operation, stage=stage,
                detail=f"numstat record has {len(fields)} fields, expected 3",
            )
        raw_added, raw_removed, raw_path = fields
        is_binary = raw_added == b"-"
        if is_binary != (raw_removed == b"-"):
            raise GitInspectionError(
                MALFORMED_OUTPUT, operation=operation, stage=stage,
                detail="numstat record mixes binary and numeric counts",
            )
        if not is_binary and not (raw_added.isdigit() and raw_removed.isdigit()):
            raise GitInspectionError(
                MALFORMED_OUTPUT, operation=operation, stage=stage,
                detail=bounded(f"numstat counts are not numeric: {record!r}"),
            )
        if raw_path:
            path = decode_text(raw_path, operation=operation, stage=stage)
        else:
            # Rename/copy: the empty path slot is followed by old then new.
            if index + 2 > len(tokens):
                raise GitInspectionError(
                    INCOMPLETE_OBSERVATION, operation=operation, stage=stage,
                    detail="numstat rename record is missing its path fields",
                )
            path = decode_text(tokens[index + 1], operation=operation, stage=stage)
            index += 2
        if not is_binary:
            added += int(raw_added)
            removed += int(raw_removed)
        else:
            binary_paths.append(path)
        paths.append(path)
    return NumstatObservation(
        lines_added=added, lines_removed=removed,
        paths=tuple(paths), binary_paths=tuple(binary_paths),
    )


def parse_status_z(
    data: str, *, operation: str, stage: str,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Parse complete `git status --porcelain -z` output into (paths, untracked).

    Records are `XY<space>path\\0`, and rename/copy records append the original
    path as a second NUL field. Paths are emitted verbatim in `-z` mode, so no
    unquoting is needed — and no record is skipped: a short or malformed entry
    means the worktree was not fully observed.
    """
    fields = data.split("\0")
    if fields and fields[-1] == "":
        fields = fields[:-1]
    elif fields:
        raise GitInspectionError(
            MALFORMED_OUTPUT, operation=operation, stage=stage,
            detail="status output is not NUL-terminated",
        )
    paths: list[str] = []
    untracked: list[str] = []
    index = 0
    while index < len(fields):
        entry = fields[index]
        index += 1
        if len(entry) < 4 or entry[2] != " ":
            raise GitInspectionError(
                MALFORMED_OUTPUT, operation=operation, stage=stage,
                detail=bounded(f"unparseable status record: {entry!r}"),
            )
        code, name = entry[:2], entry[3:]
        if "R" in code or "C" in code:
            if index >= len(fields):
                raise GitInspectionError(
                    INCOMPLETE_OBSERVATION, operation=operation, stage=stage,
                    detail="status rename record is missing its source path",
                )
            index += 1
        paths.append(name)
        if code == "??":
            untracked.append(name)
    return tuple(paths), tuple(untracked)


def count_and_preview(
    file_path: Path, max_preview_bytes: int, *, operation: str, stage: str,
) -> tuple[int, str, bool]:
    """Count a candidate file's lines while streaming, with a bounded preview.

    Returns ``(line_count, preview_text, truncated)``. Memory stays bounded
    regardless of file size: the count is exact and unbounded, but at most
    ``max_preview_bytes`` of decoded text are retained. A file that cannot be
    read fails closed — an uncounted file would understate the candidate.
    """
    line_count = 0
    preview_bytes = bytearray()
    saw_any = False
    ended_with_newline = True
    truncated = False
    try:
        with file_path.open("rb") as handle:
            while True:
                chunk = handle.read(65_536)
                if not chunk:
                    break
                saw_any = True
                line_count += chunk.count(b"\n")
                ended_with_newline = chunk.endswith(b"\n")
                remaining = max_preview_bytes - len(preview_bytes)
                if remaining > 0:
                    preview_bytes += chunk[:remaining]
                    if len(chunk) > remaining:
                        truncated = True
                else:
                    truncated = True
    except OSError as exc:
        raise GitInspectionError(
            UNREADABLE_CANDIDATE_FILE, operation=operation, stage=stage,
            detail=f"{file_path.name}: {type(exc).__name__}",
        ) from exc
    if saw_any and not ended_with_newline:
        line_count += 1
    preview = bytes(preview_bytes).decode("utf-8", errors="replace")
    return line_count, preview, truncated


def _as_text(value: object) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return "" if value is None else str(value)


def _mentions_missing_object(stderr: str) -> bool:
    """Distinguish a corrupt/absent object from an ordinary command failure."""
    lowered = stderr.lower()
    return any(marker in lowered for marker in (
        "bad object", "not a valid object", "missing blob", "missing commit",
        "missing tree", "unable to read", "object file", "does not exist",
    ))
