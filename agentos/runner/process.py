# vendored-in-spirit: agent-os agent_os/local_process.py — the detached-launch
# and cancel-roundtrip behavior is preserved; signed payloads and the workspace
# coupling are replaced by a plain JSON request dir + a small mutable registry.
"""Launch and track detached supervisor processes.

A run directory holds the full contract with the supervisor:
  request.json prompt stdout stderr exit outcome control supervisor.log
The registry table is deliberately MUTABLE operational state (live process
records), not artifacts — Run nodes in the graph are the durable record.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import ctypes
import json
import os
from pathlib import Path
import secrets
import signal
import subprocess
import sys
import threading
import time

from ..graph import Graph
from ..ids import utc_now
from . import credentials as credentials_mod
from .egress import LOG_NAME as _EGRESS_LOG, MANIFEST_NAME as _EGRESS_MANIFEST

SAFE_PATH = "/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin"
TERMINAL_PROCESS_STATUSES = ("finished", "stopped", "lost", "orphaned")

_SUPERVISOR_ARTIFACTS = frozenset({
    "request.json", "stdout", "stderr", "exit", "outcome", "control",
    "supervisor.log", _EGRESS_LOG,
})
_ATTACHMENT_PREFIX = ".supervisor-attachment-"
_ATTACHMENT_SCHEMA = 1

_REGISTRY_DDL = """
CREATE TABLE IF NOT EXISTS processes (
  run_node_id TEXT PRIMARY KEY,
  supervisor_pid INTEGER NOT NULL,
  run_dir TEXT NOT NULL,
  status TEXT NOT NULL,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS wedged_idle_samples (
  run_node_id TEXT PRIMARY KEY,
  output_bytes INTEGER,
  cpu_seconds REAL,
  sampled_at TEXT,
  window_deltas TEXT
);
"""

DEFAULT_WEDGED_IDLE_THRESHOLD = 3


class ProcessError(RuntimeError):
    def __init__(self, code: str, detail: str = "") -> None:
        self.code = code
        self.detail = detail
        super().__init__(code if not detail else f"{code}: {detail}")


@dataclass(frozen=True)
class RunPaths:
    run_dir: Path

    @property
    def request(self) -> Path: return self.run_dir / "request.json"
    @property
    def prompt(self) -> Path: return self.run_dir / "prompt"
    @property
    def stdout(self) -> Path: return self.run_dir / "stdout"
    @property
    def stderr(self) -> Path: return self.run_dir / "stderr"
    @property
    def exit(self) -> Path: return self.run_dir / "exit"
    @property
    def outcome(self) -> Path: return self.run_dir / "outcome"
    @property
    def control(self) -> Path: return self.run_dir / "control"
    @property
    def supervisor_log(self) -> Path: return self.run_dir / "supervisor.log"


@dataclass(frozen=True)
class ProcessHandle:
    run_node_id: str
    supervisor_pid: int
    paths: RunPaths

    def outcome(self) -> dict[str, object] | None:
        if not self.paths.outcome.is_file():
            return None
        try:
            return json.loads(self.paths.outcome.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None

    def exit_code(self) -> int | None:
        if not self.paths.exit.is_file():
            return None
        try:
            return int(self.paths.exit.read_text(encoding="ascii").strip())
        except (OSError, ValueError):
            return None

    def supervisor_alive(self) -> bool:
        try:
            os.kill(self.supervisor_pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        return True

    def wait(self, *, timeout_seconds: float = 15.0) -> dict[str, object]:
        """Wait for the durable outcome and the supervisor's final cleanup.

        ``outcome`` is committed before the supervisor removes ``request``.
        Waiting for both observations gives callers an explicit point after
        which the detached supervisor will no longer write in ``run_dir``.
        This is stronger than merely observing the outcome and lets owners of
        temporary run directories close them without racing final cleanup.
        """
        deadline = time.monotonic() + timeout_seconds
        committed_outcome: dict[str, object] | None = None
        supervisor_died = False
        while time.monotonic() < deadline:
            outcome = self.outcome()
            if outcome is not None:
                committed_outcome = outcome
            if (committed_outcome is not None
                    and not self.paths.request.exists()):
                if not committed_outcome.get("provider_group_dead", False):
                    raise ProcessError("wait.provider_group_survived")
                return committed_outcome
            if not self.supervisor_alive():
                supervisor_died = True
            time.sleep(0.01)

        # Include the state visible at the deadline in the classification.
        # A dead supervisor cannot make an already committed outcome unsafe:
        # request removal may still be becoming visible to this process.
        outcome = self.outcome()
        if outcome is not None:
            committed_outcome = outcome
        if committed_outcome is not None:
            if self.paths.request.exists():
                raise ProcessError("wait.supervisor_cleanup_incomplete")
            if not committed_outcome.get("provider_group_dead", False):
                raise ProcessError("wait.provider_group_survived")
            return committed_outcome
        if supervisor_died or not self.supervisor_alive():
            raise ProcessError("wait.supervisor_died_without_outcome")
        raise ProcessError("wait.timeout")

    def cancel(self, *, timeout_seconds: float = 15.0) -> dict[str, object]:
        """Write the control file, then wait for the supervisor's outcome and
        require verified group death."""
        self.paths.control.write_text(
            json.dumps({"action": "cancel", "requested_at": utc_now()}),
            encoding="utf-8",
        )
        deadline = time.monotonic() + timeout_seconds
        while time.monotonic() < deadline:
            outcome = self.outcome()
            if outcome is not None:
                if not outcome.get("provider_group_dead", False):
                    raise ProcessError("cancel.provider_group_survived")
                return outcome
            if not self.supervisor_alive() and self.outcome() is None:
                raise ProcessError("cancel.supervisor_died_without_outcome")
            time.sleep(0.05)
        raise ProcessError("cancel.timeout")

    def kill_supervisor(self) -> None:
        """Last-resort recovery action: kill the whole supervisor group."""
        try:
            os.killpg(self.supervisor_pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


@dataclass(frozen=True)
class SupervisorAttachment:
    mission_id: str
    reservation_id: str
    run_node_id: str
    handle: ProcessHandle
    run_payload: dict[str, object]


@dataclass(frozen=True)
class WedgedIdleSample:
    """One `sample_wedged_idle` observation: the persisted delta history
    after folding in this poll (unchanged if the poll was skipped), and
    whether that history now reads as wedged-idle."""
    window_deltas: list[tuple[float, float]]
    wedged: bool


def is_wedged_idle(
    window_deltas: list[tuple[float, float]],
    *, threshold: int = DEFAULT_WEDGED_IDLE_THRESHOLD,
) -> bool:
    """True iff the last `threshold` consecutive (output_delta, cpu_delta)
    windows are each EXACTLY (0, 0) -- no output byte and no process-group
    CPU second produced across every one of those polls.

    `window_deltas` is oldest-first, one entry per poll interval. Fewer than
    `threshold` windows, or any window with a nonzero output or CPU delta
    anywhere in the trailing `threshold`-sized slice, is never wedged: a
    thinking model (CPU advancing, no output) and a streaming one (output
    advancing, CPU idle between tool calls) are both legitimate progress.
    Pure and stateless -- the same input always yields the same verdict.
    """
    if threshold <= 0 or len(window_deltas) < threshold:
        return False
    return all(
        output_delta == 0 and cpu_delta == 0
        for output_delta, cpu_delta in window_deltas[-threshold:]
    )


def _ps_snapshot() -> list[tuple[int, int, int, float]] | None:
    """(pid, ppid, pgid, cumulative_cpu_seconds) for every visible process,
    read via `ps` -- the one interface common to macOS and Linux without a
    new dependency. Returns None if `ps` is unavailable or denied (a
    sandboxed environment, e.g.): callers must treat that as "no sample this
    poll", never as evidence of zero CPU.
    """
    try:
        result = subprocess.run(
            ["/bin/ps", "-Ao", "pid=,ppid=,pgid=,time="],
            capture_output=True, text=True, timeout=5, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    rows: list[tuple[int, int, int, float]] = []
    for line in result.stdout.splitlines():
        parts = line.split()
        if len(parts) != 4:
            continue
        pid_text, ppid_text, pgid_text, cpu_text = parts
        try:
            pid, ppid, pgid = int(pid_text), int(ppid_text), int(pgid_text)
        except ValueError:
            continue
        seconds = _parse_ps_cpu_time(cpu_text)
        if seconds is None:
            continue
        rows.append((pid, ppid, pgid, seconds))
    return rows


def _parse_ps_cpu_time(field: str) -> float | None:
    """Parse ps's `time=`/`cputime=` field: `[[dd-]hh:]mm:ss[.ff]`."""
    days = 0
    rest = field
    if "-" in field:
        day_text, rest = field.split("-", 1)
        try:
            days = int(day_text)
        except ValueError:
            return None
    pieces = rest.split(":")
    if not (1 <= len(pieces) <= 3):
        return None
    try:
        numbers = [float(piece) for piece in pieces]
    except ValueError:
        return None
    while len(numbers) < 3:
        numbers.insert(0, 0.0)
    hours, minutes, seconds = numbers
    return days * 86400 + hours * 3600 + minutes * 60 + seconds


def executor_cpu_sample(supervisor_pid: int) -> tuple[int, float] | None:
    """(live executor pid, its process-group's cumulative CPU seconds).

    The supervisor execs the provider CLI as its own direct child in a new
    session (`launch`'s provider Popen), so that child is the executor whose
    activity -- not the supervisor's, which mostly blocks in a wait loop --
    indicates real progress. Returns None when unobservable: the supervisor
    has no live child, `ps` failed, or the child already exited between the
    two `ps` reads it would take to disambiguate -- always advisory, never
    fabricated.
    """
    rows = _ps_snapshot()
    if not rows:
        return None
    children = sorted(pid for pid, ppid, _, _ in rows if ppid == supervisor_pid)
    if not children:
        return None
    executor_pid = children[0]
    by_pid = {pid: (ppid, pgid, seconds) for pid, ppid, pgid, seconds in rows}
    _, pgid, _ = by_pid[executor_pid]
    cpu_seconds = sum(seconds for _, _, group, seconds in rows if group == pgid)
    return executor_pid, cpu_seconds


def _parse_utc(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _seconds_between(earlier: str, later: str) -> float | None:
    try:
        return (_parse_utc(later) - _parse_utc(earlier)).total_seconds()
    except ValueError:
        return None


def _decode_window_deltas(raw: str | list | None) -> list[tuple[float, float]]:
    if not raw:
        return []
    try:
        decoded = raw if isinstance(raw, list) else json.loads(raw)
    except (TypeError, json.JSONDecodeError):
        return []
    if not isinstance(decoded, list):
        return []
    deltas: list[tuple[float, float]] = []
    for entry in decoded:
        if not (isinstance(entry, list) and len(entry) == 2):
            continue
        try:
            deltas.append((float(entry[0]), float(entry[1])))
        except (TypeError, ValueError):
            continue
    return deltas


def fold_wedged_idle(row, *, output_bytes, cpu_seconds, now,
                     min_interval_seconds=5.0, threshold=DEFAULT_WEDGED_IDLE_THRESHOLD,
                     history_limit=6) -> tuple[WedgedIdleSample, bool]:
    """Shared sampling rule; the owning store decides how to persist a sample."""
    history = _decode_window_deltas(row["window_deltas"] if row else None)
    sample = WedgedIdleSample(history, is_wedged_idle(history, threshold=threshold))
    if output_bytes is None or cpu_seconds is None:
        return sample, False
    prior_at = row["sampled_at"] if row else None
    if prior_at is not None:
        elapsed = _seconds_between(prior_at, now)
        if elapsed is not None and elapsed < min_interval_seconds:
            return sample, False
    prior_output = row["output_bytes"] if row else None
    prior_cpu = row["cpu_seconds"] if row else None
    if prior_output is not None and prior_cpu is not None:
        delta = (output_bytes - int(prior_output), cpu_seconds - float(prior_cpu))
        history = (history + [delta])[-history_limit:]
    return WedgedIdleSample(history, is_wedged_idle(history, threshold=threshold)), True


def _process_identity(pid: int) -> dict[str, object]:
    """Facts that distinguish a live process from a recycled PID."""
    try:
        pgid = os.getpgid(pid)
        sid = os.getsid(pid)
        if sys.platform == "darwin":
            process = _darwin_process_facts(pid)
        else:
            process = _procfs_process_facts(pid)
    except (OSError, ValueError) as exc:
        raise ProcessError("supervisor.identity_unobservable", str(pid)) from exc
    return {
        "pid": pid,
        "pgid": pgid,
        "sid": sid,
        **process,
    }


class _ProcBSDInfo(ctypes.Structure):
    _fields_ = [
        ("pbi_flags", ctypes.c_uint32),
        ("pbi_status", ctypes.c_uint32),
        ("pbi_xstatus", ctypes.c_uint32),
        ("pbi_pid", ctypes.c_uint32),
        ("pbi_ppid", ctypes.c_uint32),
        ("pbi_uid", ctypes.c_uint32),
        ("pbi_gid", ctypes.c_uint32),
        ("pbi_ruid", ctypes.c_uint32),
        ("pbi_rgid", ctypes.c_uint32),
        ("pbi_svuid", ctypes.c_uint32),
        ("pbi_svgid", ctypes.c_uint32),
        ("rfu_1", ctypes.c_uint32),
        ("pbi_comm", ctypes.c_char * 16),
        ("pbi_name", ctypes.c_char * 32),
        ("pbi_nfiles", ctypes.c_uint32),
        ("pbi_pgid", ctypes.c_uint32),
        ("pbi_pjobc", ctypes.c_uint32),
        ("e_tdev", ctypes.c_uint32),
        ("e_tpgid", ctypes.c_uint32),
        ("pbi_nice", ctypes.c_int32),
        ("pbi_start_tvsec", ctypes.c_uint64),
        ("pbi_start_tvusec", ctypes.c_uint64),
    ]


def _darwin_process_facts(pid: int) -> dict[str, object]:
    libproc = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
    info = _ProcBSDInfo()
    size = libproc.proc_pidinfo(
        pid, 3, 0, ctypes.byref(info), ctypes.sizeof(info))
    if size != ctypes.sizeof(info) or info.pbi_pid != pid:
        raise OSError(ctypes.get_errno(), "proc_pidinfo")
    executable = ctypes.create_string_buffer(4096)
    path_size = libproc.proc_pidpath(pid, executable, len(executable))
    if path_size <= 0:
        raise OSError(ctypes.get_errno(), "proc_pidpath")
    return {
        "started_at": f"{info.pbi_start_tvsec}.{info.pbi_start_tvusec:06d}",
        "executable": executable.value.decode("utf-8", errors="strict"),
    }


def _procfs_process_facts(pid: int) -> dict[str, object]:
    root = Path("/proc") / str(pid)
    stat = (root / "stat").read_text(encoding="utf-8")
    closing = stat.rfind(")")
    fields = stat[closing + 2:].split()
    if closing < 0 or len(fields) < 20:
        raise ValueError("malformed proc stat")
    executable = os.readlink(root / "exe")
    return {"started_at": fields[19], "executable": executable}


def _write_attachment(
    paths: RunPaths, *, supervisor_pid: int, token: str,
    identity: dict[str, object], attachment: dict[str, object],
) -> None:
    run_dir = paths.run_dir.resolve()
    run_payload = attachment.get("run_payload")
    if not isinstance(run_payload, dict):
        raise ProcessError("supervisor.attachment_payload_invalid")
    durable_run_payload = dict(run_payload)
    durable_run_payload["supervisor_pid"] = supervisor_pid
    payload = {
        "schema": _ATTACHMENT_SCHEMA,
        "token": token,
        "mission_id": attachment.get("mission_id"),
        "reservation_id": attachment.get("reservation_id"),
        "run_node_id": attachment.get("run_node_id"),
        "run_dir": run_dir.as_posix(),
        "supervisor_pid": supervisor_pid,
        "process_identity": identity,
        "run_payload": durable_run_payload,
        "created_at": utc_now(),
    }
    destination = run_dir / f"{_ATTACHMENT_PREFIX}{token}.json"
    temporary = destination.with_suffix(".tmp")
    temporary.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")
    os.replace(temporary, destination)


def identity_still_matches(
    pid: int, recorded_identity: dict[str, object],
) -> bool:
    """Fail-closed check: does `pid` still own `recorded_identity`?

    Compares only exec-stable facts (pid, pgid, sid, started_at) — see
    `matching_supervisors` for why `executable` is excluded. Any failure to
    observe the process at `pid` (already dead, permission denied,
    malformed facts) is treated as a mismatch, never raised.
    """
    if not isinstance(recorded_identity, dict):
        return False
    try:
        identity = _process_identity(pid)
    except (OSError, ValueError, ProcessError):
        return False
    stable = ("pid", "pgid", "sid", "started_at")
    return all(identity.get(key) == recorded_identity.get(key) for key in stable)


def load_recorded_identity(
    run_dir: Path, *, run_node_id: str, pid: int,
) -> dict[str, object] | None:
    """Read back the process_identity `_write_attachment` recorded for this
    run's supervisor at launch time, or None if no attachment is on disk.

    No new persistence format: this scans the same durable attachment JSON
    `matching_supervisors` reads for adoption.
    """
    try:
        expected_dir = run_dir.resolve()
        if not expected_dir.is_dir():
            return None
        for path in sorted(expected_dir.glob(f"{_ATTACHMENT_PREFIX}*.json")):
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError, json.JSONDecodeError):
                continue
            if (
                not isinstance(raw, dict)
                or raw.get("schema") != _ATTACHMENT_SCHEMA
                or raw.get("run_node_id") != run_node_id
                or raw.get("supervisor_pid") != pid
            ):
                continue
            recorded = raw.get("process_identity")
            if isinstance(recorded, dict):
                return recorded
        return None
    except OSError:
        return None


def matching_supervisors(
    *, run_dir: Path, mission_id: str, reservation_id: str,
    run_node_id: str,
) -> list[SupervisorAttachment]:
    """Return only live supervisors whose durable attachment fully matches."""
    expected_dir = run_dir.resolve()
    if not expected_dir.is_dir():
        return []
    matches: list[SupervisorAttachment] = []
    for path in sorted(expected_dir.glob(f"{_ATTACHMENT_PREFIX}*.json")):
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict) or raw.get("schema") != _ATTACHMENT_SCHEMA:
                continue
            token = raw.get("token")
            pid = raw.get("supervisor_pid")
            run_payload = raw.get("run_payload")
            if (
                not isinstance(token, str)
                or path.name != f"{_ATTACHMENT_PREFIX}{token}.json"
                or raw.get("mission_id") != mission_id
                or raw.get("reservation_id") != reservation_id
                or raw.get("run_node_id") != run_node_id
                or raw.get("run_dir") != expected_dir.as_posix()
                or not isinstance(pid, int) or pid <= 1
                or not isinstance(run_payload, dict)
                or run_payload.get("run_dir") != expected_dir.as_posix()
            ):
                continue
            recorded = raw.get("process_identity")
            if not isinstance(recorded, dict):
                continue
            # Compare only exec-stable facts. The recorded identity is
            # captured immediately after Popen, frequently BEFORE the child
            # execs, so its `executable` may be /bin/sh (or the pre-exec
            # image) while a later observation sees the final binary —
            # whole-dict equality therefore rejected genuinely live
            # supervisors under load, and adoption randomly parked missions
            # in recovery. pid + pgid + sid + started_at survive exec and
            # are exactly the recycled-pid discriminators; the executable
            # stays recorded for diagnostics but never decides identity.
            if not identity_still_matches(pid, recorded):
                continue
            identity = _process_identity(pid)
            if (
                identity.get("pgid") != pid
                or identity.get("sid") != pid
            ):
                continue
        except (OSError, ValueError, TypeError, json.JSONDecodeError, ProcessError):
            continue
        matches.append(SupervisorAttachment(
            mission_id=mission_id,
            reservation_id=reservation_id,
            run_node_id=run_node_id,
            handle=ProcessHandle(
                run_node_id=run_node_id,
                supervisor_pid=pid,
                paths=RunPaths(expected_dir),
            ),
            run_payload=dict(run_payload),
        ))
    return matches


def launch(
    *,
    run_node_id: str,
    run_dir: Path,
    argv: list[str],
    cwd: Path,
    prompt: str,
    environment: dict[str, str] | None = None,
    timeout_seconds: float,
    poll_interval_seconds: float = 0.25,
    stdin_mode: str = "prompt",
    setup_artifacts: tuple[str, ...] = (),
    attachment: dict[str, object] | None = None,
    resource_limits: dict[str, object] | None = None,
    credential_environment_keys: tuple[str, ...] = (),
    claude_launch=None, claude_authority=None,
    codex_launch=None, codex_authority=None,
) -> ProcessHandle:
    # Allow a caller to pre-create run_dir and pre-write the prompt so
    # adapters that embed prompt text in argv (e.g. Hermes --oneshot) can
    # read the file in build_argv before launch, plus the write-sandbox
    # profile (sandbox.sbpl) and egress manifest (egress.json) the caller
    # generates before wrapping the argv.
    # Unique run_id safety: a pre-created dir is accepted ONLY with those
    # setup files plus top-level artifacts explicitly declared by the adapter.
    # Supervisor-owned artifacts always mark the directory as used, even if a
    # faulty adapter declaration includes one of their names.
    if run_dir.exists():
        contents = {entry.name for entry in run_dir.iterdir()}
        allowed = ({"prompt", "sandbox.sbpl", _EGRESS_MANIFEST}
                   | set(setup_artifacts)) - _SUPERVISOR_ARTIFACTS
        if contents & _SUPERVISOR_ARTIFACTS or contents - allowed:
            raise ProcessError("run_dir.already_used", run_dir.as_posix())
    else:
        run_dir.mkdir(parents=True, exist_ok=False)
    paths = RunPaths(run_dir)
    paths.prompt.write_text(prompt, encoding="utf-8")
    paths.stdout.touch()
    paths.stderr.touch()
    from .claude_process import AUTHORITY_KEY, detached_authority
    from .codex_process import AUTHORITY_KEY as CODEX_AUTHORITY_KEY, detached_authority as codex_detached_authority
    provider_environment = environment or {"PATH": SAFE_PATH}
    if AUTHORITY_KEY in provider_environment or AUTHORITY_KEY in credential_environment_keys:
        raise ProcessError("claude.process.authority_reserved")
    if CODEX_AUTHORITY_KEY in provider_environment or CODEX_AUTHORITY_KEY in credential_environment_keys:
        raise ProcessError("codex.process.authority_reserved")
    from .executor import bootstrap_argv
    argv = bootstrap_argv(argv, cwd, run_dir, provider_environment)
    authority_payload = detached_authority(
        claude_launch, claude_authority, run_node_id=run_node_id,
        command=argv, cwd=cwd, stdin_mode=stdin_mode)
    codex_payload = codex_detached_authority(
        codex_launch, codex_authority, run_node_id=run_node_id,
        command=argv, cwd=cwd, stdin_mode=stdin_mode)
    transported_environment = dict(provider_environment)
    if authority_payload is not None:
        transported_environment[AUTHORITY_KEY] = authority_payload
        credential_environment_keys = (*credential_environment_keys, AUTHORITY_KEY)
    if codex_payload is not None:
        transported_environment[CODEX_AUTHORITY_KEY] = codex_payload
        credential_environment_keys = (*credential_environment_keys, CODEX_AUTHORITY_KEY)
    try:
        public_environment, credential_payload, credential_manifest = (
            credentials_mod.split_environment(
                transported_environment, credential_environment_keys))
    except credentials_mod.CredentialTransportError as exc:
        raise ProcessError(exc.code) from exc
    try:
        credentials_mod.reject_values_in_argv(
            argv, transported_environment,
            credential_manifest["transported_environment_keys"])
    except credentials_mod.CredentialTransportError as exc:
        raise ProcessError(exc.code) from exc
    request = {
        "argv": argv,
        "cwd": cwd.as_posix(),
        "environment": public_environment,
        "credential_environment_keys": credential_manifest[
            "transported_environment_keys"],
        "timeout_seconds": timeout_seconds,
        "poll_interval_seconds": poll_interval_seconds,
        "stdin_mode": stdin_mode,
    }
    if authority_payload is not None:
        request["claude_permission"] = True
    if codex_payload is not None:
        request["codex_app_server"] = True
    if resource_limits is not None:
        request["resource_limits"] = resource_limits
    attachment_token: str | None = None
    if attachment is not None:
        attachment_token = secrets.token_hex(24)
        request["attachment_token"] = attachment_token
    paths.request.write_text(json.dumps(request, indent=2), encoding="utf-8")
    package_root = Path(__file__).resolve().parent.parent.parent
    supervisor_env = dict(os.environ)
    existing_pythonpath = supervisor_env.get("PYTHONPATH")
    supervisor_env["PYTHONPATH"] = (
        package_root.as_posix()
        if not existing_pythonpath
        else f"{package_root.as_posix()}{os.pathsep}{existing_pythonpath}"
    )
    with paths.supervisor_log.open("ab") as log:
        supervisor = _spawn_supervisor(
            paths, supervisor_env, log,
            credential_payload=credential_payload,
            credential_keys=tuple(
                credential_manifest["transported_environment_keys"]),
        )
    if attachment is not None and attachment_token is not None:
        try:
            identity = _process_identity(supervisor.pid)
            _write_attachment(
                paths, supervisor_pid=supervisor.pid,
                token=attachment_token, identity=identity,
                attachment=attachment,
            )
        except BaseException:
            try:
                os.killpg(supervisor.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            try:
                supervisor.wait(timeout=2)
            except (subprocess.SubprocessError, OSError):
                pass
            raise
    # The supervisor is detached (own session); reap it in the background so
    # this process never accumulates zombies. The handle tracks it by pid.
    threading.Thread(target=supervisor.wait, daemon=True).start()
    return ProcessHandle(
        run_node_id=run_node_id, supervisor_pid=supervisor.pid, paths=paths,
    )


def _spawn_supervisor(
    paths: RunPaths, environment: dict[str, str], log, *,
    credential_payload: bytes, credential_keys: tuple[str, ...],
) -> subprocess.Popen[bytes]:
    command = [
        sys.executable, "-m", "agentos.runner.supervisor",
        paths.request.as_posix()]
    if not credential_keys:
        return subprocess.Popen(
            command, cwd=paths.run_dir, env=environment,
            stdin=subprocess.DEVNULL, stdout=log, stderr=log,
            start_new_session=True, close_fds=True)
    read_fd, write_fd = os.pipe()
    supervisor: subprocess.Popen[bytes] | None = None
    child_environment = {
        **environment, credentials_mod.FD_ENV: str(read_fd)}
    try:
        supervisor = subprocess.Popen(
            command, cwd=paths.run_dir, env=child_environment,
            stdin=subprocess.DEVNULL, stdout=log, stderr=log,
            start_new_session=True, close_fds=True, pass_fds=(read_fd,))
        os.close(read_fd)
        read_fd = -1
        view = memoryview(credential_payload)
        while view:
            view = view[os.write(write_fd, view):]
        os.close(write_fd)
        write_fd = -1
        return supervisor
    except BaseException:
        if supervisor is not None:
            try:
                os.killpg(supervisor.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            try:
                supervisor.wait(timeout=2)
            except (OSError, subprocess.SubprocessError):
                pass
        raise
    finally:
        if read_fd >= 0:
            os.close(read_fd)
        if write_fd >= 0:
            os.close(write_fd)


class ProcessRegistry:
    """Mutable operational record of live supervisors (NOT artifacts)."""

    def __init__(self, graph: Graph) -> None:
        self._graph = graph
        with graph.lock, graph.operational() as conn:
            conn.executescript(_REGISTRY_DDL)

    def record(self, handle: ProcessHandle) -> None:
        now = utc_now()
        with self._graph.lock, self._graph.operational() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO processes"
                "(run_node_id, supervisor_pid, run_dir, status, created_at, updated_at)"
                " VALUES(?,?,?,?,?,?)",
                (handle.run_node_id, handle.supervisor_pid,
                 handle.paths.run_dir.as_posix(), "running", now, now),
            )

    def mark(self, run_node_id: str, status: str) -> None:
        with self._graph.lock, self._graph.operational() as conn:
            conn.execute(
                "UPDATE processes SET status = ?, updated_at = ? WHERE run_node_id = ?",
                (status, utc_now(), run_node_id),
            )

    def get(self, run_node_id: str) -> ProcessHandle | None:
        with self._graph.lock:
            row = self._graph.operational().execute(
                "SELECT * FROM processes WHERE run_node_id = ?", (run_node_id,)
            ).fetchone()
        if row is None:
            return None
        return ProcessHandle(
            run_node_id=row["run_node_id"],
            supervisor_pid=row["supervisor_pid"],
            paths=RunPaths(Path(row["run_dir"])),
        )

    def sample_wedged_idle(
        self, run_node_id: str, *,
        output_bytes: int | None, cpu_seconds: float | None,
        min_interval_seconds: float = 5.0,
        threshold: int = DEFAULT_WEDGED_IDLE_THRESHOLD,
        history_limit: int = 6,
    ) -> WedgedIdleSample:
        """Fold one (stdout bytes, executor process-group CPU seconds)
        observation into the persisted per-run delta history and classify
        it with `is_wedged_idle`.

        Advisory and fail-open on every axis:
          - `output_bytes`/`cpu_seconds` of None means this poll's reading
            was unobservable (`ps` denied, supervisor gone, ...) -- the poll
            is skipped entirely, never recorded as a fabricated zero delta.
          - A poll less than `min_interval_seconds` after the last RECORDED
            sample is also skipped, so a caller polling far faster than the
            real executor produces observable progress (a tight test loop,
            say) cannot manufacture a false "flat" streak out of samples
            taken before any real work could have happened.
          - An unknown `run_node_id` (no registry row) returns an empty,
            not-wedged sample rather than raising.
        Both skip paths leave persisted state untouched, so the next actual
        sample is still compared against the last one that really landed.
        """
        now = utc_now()
        with self._graph.lock, self._graph.operational() as conn:
            known = conn.execute(
                "SELECT 1 FROM processes WHERE run_node_id = ?", (run_node_id,),
            ).fetchone()
            if known is None:
                return WedgedIdleSample(window_deltas=[], wedged=False)
            row = conn.execute(
                "SELECT output_bytes, cpu_seconds, sampled_at, window_deltas "
                "FROM wedged_idle_samples WHERE run_node_id = ?",
                (run_node_id,),
            ).fetchone()
            sample, changed = fold_wedged_idle(
                row, output_bytes=output_bytes, cpu_seconds=cpu_seconds, now=now,
                min_interval_seconds=min_interval_seconds, threshold=threshold, history_limit=history_limit)
            if not changed:
                return sample
            conn.execute(
                "INSERT OR REPLACE INTO wedged_idle_samples"
                "(run_node_id, output_bytes, cpu_seconds, sampled_at, window_deltas)"
                " VALUES(?,?,?,?,?)",
                (run_node_id, output_bytes, cpu_seconds, now,
                 json.dumps(sample.window_deltas)),
            )
        return sample

    def active(self) -> list[dict[str, object]]:
        with self._graph.lock:
            rows = self._graph.operational().execute(
                "SELECT * FROM processes WHERE status = 'running'"
            ).fetchall()
        return [dict(row) for row in rows]

    @staticmethod
    def normalize_cutoff(value: str) -> str:
        raw = str(value or "").strip()
        try:
            parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ProcessError("process_compaction.invalid_before", raw) from exc
        if parsed.tzinfo is None:
            raise ProcessError(
                "process_compaction.before_timezone_required", raw,
            )
        return parsed.astimezone(timezone.utc).isoformat(
            timespec="milliseconds",
        ).replace("+00:00", "Z")

    def terminal_candidates(self, *, before: str) -> list[dict[str, object]]:
        """Old terminal rows whose immutable Run already carries the evidence."""
        cutoff = self.normalize_cutoff(before)
        placeholders = ",".join("?" for _ in TERMINAL_PROCESS_STATUSES)
        with self._graph.lock:
            conn = self._graph.operational()
            rows = conn.execute(
                "SELECT run_node_id, supervisor_pid, run_dir, status, "
                "created_at, updated_at FROM processes "
                f"WHERE status IN ({placeholders}) AND updated_at < ? "
                "ORDER BY run_node_id",
                (*TERMINAL_PROCESS_STATUSES, cutoff),
            ).fetchall()
            active_runs: set[str] = set()
            tables = {
                str(row["name"]) for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'",
                ).fetchall()
            }
            if "missions" in tables:
                state = (
                    "COALESCE(w.state,m.state)"
                    if "mission_workflow" in tables else "m.state"
                )
                join = (
                    " LEFT JOIN mission_workflow AS w "
                    "ON w.mission_id=m.mission_id"
                    if "mission_workflow" in tables else ""
                )
                active_runs = {
                    str(row["run_id"]) for row in conn.execute(
                        f"SELECT m.run_id FROM missions AS m{join} "
                        "WHERE m.run_id IS NOT NULL "
                        f"AND {state} IN ('RUNNING','VERIFYING','REVIEWING')",
                    ).fetchall()
                }

            candidates: list[dict[str, object]] = []
            for source in rows:
                row = dict(source)
                run_id = str(row["run_node_id"])
                if run_id in active_runs:
                    continue
                run = self._graph.get(run_id)
                if run is None or run.type != "Run":
                    raise ProcessError(
                        "process_compaction.run_evidence_missing", run_id,
                    )
                if not self._graph.verify(run_id):
                    raise ProcessError(
                        "process_compaction.run_evidence_invalid", run_id,
                    )
                if (
                    run.payload.get("supervisor_pid") != row["supervisor_pid"]
                    or run.payload.get("run_dir") != row["run_dir"]
                ):
                    raise ProcessError(
                        "process_compaction.run_evidence_mismatch", run_id,
                    )
                row["run_digest"] = run.digest
                candidates.append(row)
        return candidates

    def compact_terminal(
        self, *, before: str, expected: list[dict[str, object]],
    ) -> int:
        """Delete exactly a revalidated candidate set; Run nodes remain intact."""
        cutoff = self.normalize_cutoff(before)
        with self._graph.lock:
            conn = self._graph.operational()
            conn.execute("BEGIN IMMEDIATE")
            try:
                current = self.terminal_candidates(before=cutoff)
                if current != expected:
                    raise ProcessError("process_compaction.plan_changed")
                for row in current:
                    deleted = conn.execute(
                        "DELETE FROM processes WHERE run_node_id=? "
                        "AND supervisor_pid=? AND run_dir=? AND status=? "
                        "AND created_at=? AND updated_at=?",
                        (
                            row["run_node_id"], row["supervisor_pid"],
                            row["run_dir"], row["status"],
                            row["created_at"], row["updated_at"],
                        ),
                    )
                    if deleted.rowcount != 1:
                        raise ProcessError(
                            "process_compaction.row_changed",
                            str(row["run_node_id"]),
                        )
                conn.commit()
            except Exception:
                conn.rollback()
                raise
        return len(expected)
