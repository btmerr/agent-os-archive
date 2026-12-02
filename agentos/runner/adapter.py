"""The pluggable engine seam.

An adapter owns three things: where its executable lives, how to build the
argv for one bounded run in one worktree, and how to read its output stream.
Process lifecycle (launch, poll, cancel, group kill, timeout) belongs to the
supervisor; bounds enforcement belongs to the overseer. Adapters never receive
the mission bureaucracy — worktree path, prompt, model. That's it.

Repo-config isolation lives in build_argv itself: each adapter emits its
first-party isolation flags by default so every real call site (service
dispatch, remote launch, engine-health canaries) inherits isolation with
zero call-site changes. isolation_flags() reports what build_argv applies
(or the honest empty-with-reason when the CLI has no first-party equivalent).
"""

from __future__ import annotations

import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping, Protocol

from .egress import EgressPolicy, ExecutorCell, write_manifest
from .process import _SUPERVISOR_ARTIFACTS

# Honest reason when an engine has no first-party repo-config isolation flag.
# Do not invent argv tokens; callers and future receipts report this constant.
NO_FIRST_PARTY_ISOLATION = "no_first_party_isolation"


def default_isolation_flags() -> tuple[tuple[str, ...], str]:
    """Base default: empty isolation argv plus the no-first-party reason."""
    return (), NO_FIRST_PARTY_ISOLATION


class AdapterError(RuntimeError):
    def __init__(self, code: str, detail: str = "") -> None:
        self.code = code
        self.detail = detail
        super().__init__(code if not detail else f"{code}: {detail}")


def is_remote_only(adapter) -> bool:
    """True when this host has no local CLI and only a Fly host runs the engine."""
    # An explicit True only: a stand-in adapter (a test Mock) answers any
    # attribute with a truthy object and must still count as local.
    return getattr(adapter, "remote_only", False) is True


def local_engines(engines: Mapping[str, object]) -> dict[str, object]:
    """The engines this host can launch with its own CLI."""
    return {name: adapter for name, adapter in engines.items()
            if not is_remote_only(adapter)}


# Typed values a run's supervisor process may be launched with; anything else
# is a prepare-time programming error, not a runtime surprise (see process.py
# launch()'s stdin_mode contract).
STDIN_MODES = frozenset({"prompt", "devnull"})


@dataclass(frozen=True)
class RunContext:
    """What one bounded launch needs to decide its argv/environment/sandbox.

    Adapters never receive the mission bureaucracy (see module docstring);
    this is the same "worktree, prompt, model" boundary, widened only for
    facts a prepare_run seam genuinely needs: the run's own directory, and
    the already-decided codex execution mode/session identity (the fresh-vs-
    resume POLICY that produces them lives in service.py, out of scope here).
    """
    worktree: Path
    run_dir: Path
    prompt_path: Path
    model: str | None = None
    network: bool = False
    effort: str | None = None
    execution_mode: str | None = None
    session_id: str | None = None
    codex_session_home: Path | None = None
    # Set only by the remote supervisor launched inside its attested OS cell.
    inherited_write_containment: bool = False
    # The executor egress cell decided by the service from the mission and
    # the scope.executor_egress policy (runner/egress.py). None, like an
    # "open" policy, keeps the engine's own network posture.
    egress: EgressPolicy | None = None
    dependency_projects: tuple[tuple[str, str], ...] = ()


def executor_cell(adapter: object, context: RunContext) -> ExecutorCell | None:
    """The scoped egress cell for this launch, or None when egress stays open.

    Fails closed when the cell is requested for an adapter that declares no
    API hosts: a proxy with an empty allow-list would strand the engine at
    its first request, which is a dead run dressed up as containment.
    """
    policy = context.egress
    if policy is None or policy.mode != "scoped":
        return None
    hosts = tuple(getattr(adapter, "egress_hosts", ()))
    engine = str(getattr(adapter, "engine_id", "?"))
    if not hosts:
        raise AdapterError("run.egress_hosts_missing", engine)
    return ExecutorCell(engine, hosts, policy)


@dataclass(frozen=True)
class PreparedRun:
    """Everything process.launch() needs for one bounded run, decided once.

    setup_artifacts is validated here, at prepare time, against process.py's
    reserved supervisor-owned artifact names -- a colliding declaration is an
    adapter programming error and should fail before a process ever spawns,
    not resurface as a late run_dir.already_used at launch.
    """
    argv: tuple[str, ...]
    environment: Mapping[str, str]
    stdin_mode: str = "prompt"
    setup_artifacts: tuple[str, ...] = ()
    spawn_gap_seconds: float = 0.0
    # Explicit CLI input applied at prepare time; None leaves legacy/default
    # effort unknown. This does not attest the provider's internal reasoning.
    effective_execution_effort: str | None = None

    def __post_init__(self) -> None:
        if self.stdin_mode not in STDIN_MODES:
            raise AdapterError("prepared_run.stdin_mode_invalid", self.stdin_mode)
        reserved = set(self.setup_artifacts) & _SUPERVISOR_ARTIFACTS
        if reserved:
            raise AdapterError(
                "prepared_run.setup_artifact_reserved", ", ".join(sorted(reserved)))


def prepare_state_root(context: RunContext) -> str:
    """Create disposable executor state beside the run's other artifacts.

    Keeping it under run_dir gives it the run's write allowance and lifetime,
    without adding test state to the worktree or the resulting candidate.
    """
    root = context.run_dir / "state-root"
    if root.is_symlink():
        raise AdapterError('dependency.scratch_symlink')
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    root.chmod(0o700)
    return root.as_posix()


def prepare_tool_environment(context: RunContext, *, tool_path: str) -> dict[str, str]:
    import json
    from .executor import environment
    root = prepare_state_root(context)
    result = {'AGENTOS_STATE_ROOT': root, **{key: value for key, value in
        environment(Path(root) / 'dependencies').items() if not key.startswith('XDG_')}}
    result['AGENTOS_DEPENDENCY_PREPARATION'] = json.dumps({
        'projects': context.dependency_projects, 'network': context.network,
        'contained': context.inherited_write_containment})
    return result


def apply_write_sandbox(
    argv: list[str], *, adapter: object, context: RunContext,
    extra_writable: tuple[Path | str, ...] = (),
) -> list[str]:
    """Wrap argv in the run's sandbox-exec profile, written to run_dir/sandbox.sbpl.

    On Linux, when the host reports bubblewrap, the same write roots go
    through ``linux_sandbox.contained_argv`` instead and no profile file is
    written.

    Fails closed (AdapterError) when sandbox-exec is unavailable rather than
    ever returning an unwrapped argv for an adapter that declared
    needs_write_sandbox -- the same fail-closed contract service.py applies
    today at launch time. The adapter's ``sandbox_extra_writable`` roots and
    any per-launch ``extra_writable`` roots join the profile.

    When the context asks for the executor egress cell the profile is also
    egress-contained (loopback only) and run_dir/egress.json records the
    allow-list; the supervisor reads that manifest, runs the proxy, and hands
    the engine HTTPS_PROXY.

    In every branch, including a launch that is already contained, the
    engine starts through ``sandbox.cleaner_argv``: no GIT_*, PYTHON*, LD_*
    or DYLD_* variable reaches it, and its PATH is ``sandbox.LAUNCH_PATH``.
    """
    from . import sandbox
    argv = [*sandbox.cleaner_argv(), *argv]
    if context.inherited_write_containment is True:
        if executor_cell(adapter, context) is not None:
            raise AdapterError("run.inherited_egress_cell_unsupported")
        return argv
    capability = sandbox.host_write_sandbox_capability()
    if capability.name == "bubblewrap":
        return _bubblewrap_argv(argv, adapter=adapter, context=context,
                                extra_writable=extra_writable)
    if not capability.os_enforced or not Path(sandbox.SANDBOX_EXEC).exists():
        raise AdapterError("run.sandbox_unavailable", sandbox.SANDBOX_EXEC)
    cell = executor_cell(adapter, context)
    profile_path = context.run_dir / "sandbox.sbpl"
    profile_path.write_text(
        sandbox.build_profile(
            worktree=context.worktree, run_dir=context.run_dir,
            network=context.network,
            extra_writable=(*getattr(adapter, "sandbox_extra_writable", ()),
                            *extra_writable),
            egress_contained=cell is not None,
        ),
        encoding="utf-8",
    )
    if cell is not None:
        write_manifest(context.run_dir, cell)
    return sandbox.wrap_argv(argv, profile_path=profile_path)


def _bubblewrap_argv(
    argv: list[str], *, adapter: object, context: RunContext,
    extra_writable: tuple[Path | str, ...],
) -> list[str]:
    """Linux: the same write roots as the Seatbelt profile, through bubblewrap.

    The egress cell is refused here, never weakened: its kernel half keys an
    nftables rule on a dedicated run uid, which only a root launcher can
    provide (the Fly worker's remote launcher, ``runner/remote.py``).

    On Linux, the only host that reports bubblewrap, the launch is first
    qualified as the payload will run: as this process's own non-root
    user, in a cell with the same write roots
    (``linux_sandbox.qualify_local_launch``). A failed, missing, malformed
    or timed-out probe refuses with its name before any payload argv
    exists, and the passing drill's record is bound read-only into the cell.
    """
    from . import linux_sandbox
    if executor_cell(adapter, context) is not None:
        raise AdapterError("run.sandbox_unavailable",
                           "bubblewrap: the egress cell needs a dedicated run identity")
    roots = {"worktree": context.worktree, "run_dir": context.run_dir, "extra_writable": (
        *getattr(adapter, "sandbox_extra_writable", ()), *extra_writable)}
    record = ()
    if sys.platform.startswith("linux"):
        try:
            record = (linux_sandbox.qualify_local_launch(argv, **roots),)
        except linux_sandbox.LinuxSandboxError as exc:
            raise AdapterError(exc.code, exc.detail) from exc
    return linux_sandbox.contained_argv(argv, read_only=record, **roots)


@dataclass
class StreamSummary:
    """Best-effort enrichment parsed from an engine's output stream.

    The supervisor's observed exit code proves process completion. The harness
    may also require adapter-parsed terminal claims before it accepts candidate
    completion. Other fields add detail such as cost and resume session id."""
    final_message: str | None = None
    session_id: str | None = None
    tokens: int | None = None
    input_tokens: int | None = None
    cached_input_tokens: int | None = None
    cache_creation_input_tokens: int | None = None
    output_tokens: int | None = None
    reasoning_output_tokens: int | None = None
    compactions: int | None = None
    corrective_turns: int | None = None
    correctness: bool | None = None
    cost_usd: float | None = None
    event_count: int = 0
    errors: list[str] = field(default_factory=list)
    # True when a system task_updated(status=killed) event trails the last
    # assistant/result content event in the stream: the run ended its final
    # message while still depending on a backgrounded tool call, which the
    # process then killed at exit rather than the executor waiting on it.
    background_task_killed_after_final: bool = False


class EngineAdapter(Protocol):
    engine_id: str
    claim_write: str
    claim_read: str
    claim_egress_network_false: str

    # Top-level run-directory entries created by environment_for_run or other
    # adapter setup before supervisor launch. Adapters that do not opt in have
    # no additional allowances; supervisor lifecycle artifacts are never
    # permitted, even if mistakenly declared here.
    setup_artifacts: tuple[str, ...] = ()

    # Optional engine-specific addendum appended to every executor prompt
    # (local and remote launch alike) after the shared harness contract.
    # Adapters that do not opt in leave this unset; the service reads it
    # with getattr(..., "prompt_note", ""), so absence and "" are equivalent.
    prompt_note: str = ""

    def resolve_executable(self) -> Path: ...

    def build_argv(
        self, *, worktree: Path, model: str | None = None,
        network: bool = False, prompt_path: Path | None = None,
    ) -> list[str]:
        """Build the argv for one bounded run.

        MUST apply first-party repo-config isolation by default (see
        isolation_flags). Call sites must not need to opt in.
        """
        ...

    def isolation_flags(self) -> tuple[tuple[str, ...], str | None]:
        """Report first-party repo-config isolation argv tokens.

        Returns (flags, reason). Non-empty flags with reason=None means
        build_argv always emits those tokens. Empty flags with a reason
        constant (typically NO_FIRST_PARTY_ISOLATION) means the CLI has no
        first-party equivalent — do not fabricate flags.

        Default for engines that do not override: default_isolation_flags().
        """
        ...

    def environment(self) -> dict[str, str]: ...

    # Legacy low-level seam retained for direct adapter diagnostics. Engine
    # launch consumers use prepare_run so argv, environment, containment,
    # stdin, setup artifacts, and spawn posture are decided together.
    def environment_for_run(
        self, *, run_dir: Path, network: bool,
    ) -> dict[str, str]: ...

    # Required launch seam. Every registered execution adapter implements it;
    # callers do not reconstruct launch facts from optional attributes.
    def prepare_run(self, context: RunContext) -> PreparedRun: ...

    def parse_stream(self, stdout_text: str) -> StreamSummary: ...


#: The Fly worker image's record of its pinned engine CLIs and where they
#: live (``containers/worker/Dockerfile``). The record marks a worker host.
WORKER_PIN_RECORD = Path("/usr/local/share/agentos-engine-versions.txt")
WORKER_BIN = Path("/usr/local/bin")


def worker_pinned_executable(name: str) -> Path | None:
    """On a Fly worker, the image's pinned CLI; elsewhere ``None``.

    A worker's login volume outlives image updates, so a CLI that updates
    itself under HOME would silently replace the pinned version. A worker
    uses only the image's binary; the Fly engine canary reports a differing
    volume copy instead of running it.
    """
    return WORKER_BIN / name if WORKER_PIN_RECORD.is_file() else None


def resolve_fixed(candidates: tuple[Path, ...], *, name: str) -> Path:
    """Select an executable from a fixed host policy, never the invoking PATH."""
    for candidate in candidates:
        expanded = candidate.expanduser()
        if expanded.is_file():
            return expanded.resolve()
    raise AdapterError("executable.missing", name)
