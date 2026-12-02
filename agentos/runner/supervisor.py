# vendored: agent-os agent_os/process_supervisor.py (audited spine), heavily
# slimmed — the signed launch-permit/two-phase ceremony and multi-digest
# binding are removed; the proven mechanics are preserved where it counts:
# detached session, explicit process-group cancellation with verified death,
# cancel-via-control-file linearization, and atomic outcome/exit files.
"""Detached supervisor for one execution attempt.

Runs as `python3 -m agentos.runner.supervisor <request.json>`, survives the
parent (cockpit/CLI) exiting, and always leaves an outcome file + exit file
behind. Mid-run drift checks (diff size, writable paths) belong to the
service's poll loop, not here — this process owns lifecycle only.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import select
import signal
import subprocess
import sys
import time

from . import egress as egress_mod
from . import credentials as credentials_mod
from . import resources as resources_mod
from .linux_sandbox import executor_argv
from .process import RunPaths
from .resource_exec import LIMITS_ENV, PROVIDER_PYTHONPATH_ENV, READY_FD_ENV


def main(argv: list[str] | None = None) -> int:
    values = argv if argv is not None else sys.argv[1:]
    if len(values) != 1:
        return 64
    request_path = Path(values[0]).resolve()
    if request_path.name != "request.json":
        return 64
    paths = RunPaths(request_path.parent)
    provider: subprocess.Popen[bytes] | None = None
    provider_pgid: int | None = None
    cell: egress_mod.RunCell | None = None
    resource_observation: dict[str, object] | None = None
    started_at = _utc_now()
    try:
        request = json.loads(request_path.read_text(encoding="utf-8"))
        _validate_paths(paths, request)
        command = _command(request)
        from .claude_process import AUTHORITY_KEY, run_detached_claude
        from .codex_process import AUTHORITY_KEY as CODEX_AUTHORITY_KEY, run_detached_codex
        environment = _environment(request)
        if AUTHORITY_KEY in environment:
            raise SupervisorError("claude.process.authority_reserved")
        if CODEX_AUTHORITY_KEY in environment:
            raise SupervisorError("codex.process.authority_reserved")
        credential_environment = _credential_environment(request)
        claude_authority = credential_environment.pop(AUTHORITY_KEY, None)
        codex_authority = credential_environment.pop(CODEX_AUTHORITY_KEY, None)
        permission = request.get("claude_permission") is True
        app_server = request.get("codex_app_server") is True
        if (permission != (claude_authority is not None)
                or ("--permission-prompt-tool" in command and not permission)):
            raise SupervisorError("claude.process.authority_missing_or_mismatched")
        if (app_server != (codex_authority is not None) or (permission and app_server)
                or ("app-server" in command and not app_server)):
            raise SupervisorError("codex.process.authority_missing_or_mismatched")
        if set(environment) & set(credential_environment):
            raise SupervisorError("credentials.request_contains_value")
        environment.update(credential_environment)
        cwd = Path(str(request["cwd"])).resolve(strict=True)
        # The executor egress cell: the adapter left egress.json beside the
        # profile; this process owns the proxy for exactly the provider's
        # lifetime and holds the only descriptor that writes egress.log. A
        # malformed manifest is a supervisor failure, never an open launch.
        cell = _start_cell(paths)
        if cell is not None:
            environment = {**environment, **cell.environment}
        executable = Path(command[0])
        if not executable.is_absolute() or not executable.is_file():
            raise SupervisorError("runtime.executable_missing")

        # Compatibility field used by the service watchdog as an expected
        # duration. Only a separate validated resource plan makes it a hard
        # deadline; legacy and v1 requests retain observation-only behavior.
        # Opt-in approval streams also require a hard owner deadline.
        _positive(request, "timeout_seconds", maximum=7 * 24 * 3600)
        poll_interval = _positive(request, "poll_interval_seconds", maximum=1.0)

        def started(child, observation):
            nonlocal provider, provider_pgid, resource_observation
            provider, provider_pgid, resource_observation = child, child.pid, observation

        if permission or app_server:
            drive = run_detached_codex if app_server else run_detached_claude
            with paths.stdout.open("ab", buffering=0) as stdout, paths.stderr.open("ab", buffering=0) as stderr:
                result = drive(
                    codex_authority if app_server else claude_authority,
                    command=command, cwd=cwd, environment=environment,
                    prompt=paths.prompt.read_text(encoding="utf-8"), stdout=stdout, stderr=stderr,
                    hard_deadline_seconds=float(request["timeout_seconds"]),
                    poll_interval=poll_interval,
                    cancelled=lambda: _control_action(paths.control) == "cancel",
                    credential_environment_keys=tuple(credential_environment),
                    resource_limits=request.get("resource_limits"), provider_started=started)
            status, exit_code = result.status, result.exit_code
            reasons = _result_reasons(status, exit_code)
        else:
            stdin_source = os.devnull if request.get("stdin_mode") == "devnull" else paths.prompt
            with open(stdin_source, "rb") as prompt, paths.stdout.open("ab", buffering=0) as stdout, paths.stderr.open("ab", buffering=0) as stderr:
                provider, resource_observation = _start_provider(
                    command, cwd=cwd, environment=environment,
                    stdin=prompt, stdout=stdout, stderr=stderr,
                    requested_resources=request.get("resource_limits"))
            provider_pgid = provider.pid
            _validate_provider_group(provider)
            status, reasons, exit_code = _wait_provider(provider, resource_observation, paths, poll_interval)
        provider_pid = provider.pid

        if exit_code is None:
            exit_code = provider.wait()
        else:
            provider.wait()
        group_dead = not _group_alive(provider_pgid)
        if not group_dead:
            _terminate_group(provider)
            if _group_alive(provider_pgid):
                raise SupervisorError("runtime.provider_group_survived")
            reasons.append("runtime.provider_group_reaped")
        # exit is written BEFORE outcome: outcome is the commit record, and
        # consumers that see it may immediately read the exit file.
        logical = {"cancelled": 130, "timed_out": 124}.get(
            status, int(exit_code))
        _write_exit(paths.exit, logical)
        _write_outcome(
            paths.outcome, status=status, reasons=reasons,
            provider_pid=provider_pid, provider_pgid=provider_pgid,
            provider_exit_code=exit_code, provider_group_dead=True,
            started_at=started_at, resource_limits=resource_observation,
        )
        return 0
    except BaseException as exc:
        group_dead = True
        if provider is not None and provider_pgid is not None and _group_alive(provider_pgid):
            try:
                _terminate_group(provider)
            except BaseException:
                group_dead = not _group_alive(provider_pgid)
        cancelled_before_launch = getattr(exc, "code", None) in (
            "claude.process.cancelled_before_launch", "codex.process.cancelled_before_launch")
        try:
            _write_exit(paths.exit, 130 if cancelled_before_launch else 125)
        except OSError:
            pass
        try:
            _write_outcome(
                paths.outcome, status="cancelled" if cancelled_before_launch else "supervisor_failed",
                reasons=["runtime.cancelled" if cancelled_before_launch
                         else getattr(exc, "code", type(exc).__name__)],
                provider_pid=provider.pid if provider is not None else None,
                provider_pgid=provider_pgid,
                provider_exit_code=provider.poll() if provider is not None else None,
                provider_group_dead=group_dead, started_at=started_at,
                resource_limits=resource_observation,
            )
        except BaseException:
            pass
        return 0
    finally:
        if cell is not None:
            cell.stop()
        paths.prompt.unlink(missing_ok=True)
        request_path.unlink(missing_ok=True)


def _wait_provider(provider, resource_observation, paths, poll_interval):
    deadline = (time.monotonic() + float(resource_observation["requested"]["hard_deadline_seconds"])
                if resource_observation is not None else None)
    status = "succeeded"
    reasons: list[str] = []
    exit_code: int | None = None
    while True:
        exit_code = provider.poll()
        if exit_code is not None:
            if exit_code != 0:
                status = "provider_failed"
                reasons = [
                    "runtime.cpu_limit_exceeded"
                    if exit_code == -signal.SIGXCPU
                    else "adapter.exit_nonzero"]
            break
        if deadline is not None and time.monotonic() >= deadline:
            status = "timed_out"
            reasons = ["runtime.deadline_exceeded"]
            exit_code = _terminate_group(provider)
            break
        control = _control_action(paths.control)
        if control == "cancel":
            # Linearization point: a provider already terminal here keeps
            # its natural result; otherwise the cancel wins.
            exit_code = provider.poll()
            if exit_code is not None:
                if exit_code != 0:
                    status = "provider_failed"
                    reasons = ["adapter.exit_nonzero"]
                break
            status = "cancelled"
            reasons = ["runtime.cancelled"]
            exit_code = _terminate_group(provider)
            break
        time.sleep(poll_interval)

    return status, reasons, exit_code


def _result_reasons(status, code):
    if status == "provider_failed":
        return ["runtime.cpu_limit_exceeded" if code == -signal.SIGXCPU else "adapter.exit_nonzero"]
    return {"timed_out": ["runtime.deadline_exceeded"], "cancelled": ["runtime.cancelled"]}.get(status, [])


def _start_cell(paths: RunPaths) -> egress_mod.RunCell | None:
    try:
        return egress_mod.start_cell(paths.run_dir)
    except egress_mod.EgressError as exc:
        raise SupervisorError(exc.code) from exc


def _start_provider(
    command: list[str], *, cwd: Path, environment: dict[str, str],
    stdin, stdout, stderr, requested_resources: object,
) -> tuple[subprocess.Popen[bytes], dict[str, object] | None]:
    command = executor_argv(command)
    if requested_resources is None:
        return subprocess.Popen(
            command, cwd=cwd, env=environment, shell=False,
            stdin=stdin, stdout=stdout, stderr=stderr,
            start_new_session=True, close_fds=True), None
    try:
        requested = resources_mod.validate(requested_resources)
        applied = resources_mod.applied_limits(requested)
    except resources_mod.ResourceLimitError as exc:
        raise SupervisorError(exc.code) from exc
    ready_read, ready_write = os.pipe()
    child_environment = {
        **environment,
        LIMITS_ENV: json.dumps(applied, sort_keys=True, separators=(",", ":")),
        READY_FD_ENV: str(ready_write),
        PROVIDER_PYTHONPATH_ENV: json.dumps(environment.get("PYTHONPATH")),
        "PYTHONPATH": os.environ.get("PYTHONPATH", ""),
    }
    # -B keeps the trusted wrapper from writing .pyc bytecode into the
    # harness package while it imports resource_exec; a concurrent verifier
    # hashing the package would otherwise see the file inventory change.
    wrapped = [
        sys.executable, "-B", "-m", "agentos.runner.resource_exec", "--", *command]
    try:
        try:
            provider = subprocess.Popen(
                wrapped, cwd=cwd, env=child_environment, shell=False,
                stdin=stdin, stdout=stdout, stderr=stderr,
                start_new_session=True, close_fds=True, pass_fds=(ready_write,),
            )
        finally:
            os.close(ready_write)
        ready, _, _ = select.select([ready_read], [], [], 5.0)
        observed = os.read(ready_read, 16 * 1024) if ready else b""
    finally:
        os.close(ready_read)
    expected = json.dumps(
        applied, sort_keys=True, separators=(",", ":")).encode("utf-8")
    if observed != expected:
        try:
            _terminate_group(provider)
        except (OSError, SupervisorError):
            pass
        raise SupervisorError("runtime.resources_not_applied")
    return provider, {"requested": requested, "applied": applied}


class SupervisorError(RuntimeError):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


# Legacy request.json payloads (written before run-directory artifacts were
# derived from the request path itself) may still carry these fields during
# a rollout overlap. Tolerated only when present as a string naming exactly
# the corresponding derived canonical path -- no field may redirect an
# artifact elsewhere.
_LEGACY_PATH_FIELDS = {
    "prompt_path": "prompt",
    "stdout_path": "stdout",
    "stderr_path": "stderr",
    "exit_path": "exit",
    "outcome_path": "outcome",
    "control_path": "control",
}


def _validate_paths(paths: RunPaths, request: dict[str, object]) -> None:
    for field, attr in _LEGACY_PATH_FIELDS.items():
        if field not in request:
            continue
        value = request[field]
        if not isinstance(value, str) or Path(value).resolve() != getattr(paths, attr):
            raise SupervisorError("runtime.process_path_invalid")
    for attr in _LEGACY_PATH_FIELDS.values():
        if getattr(paths, attr).is_symlink():
            raise SupervisorError("runtime.process_path_invalid")


def _command(request: dict[str, object]) -> list[str]:
    value = request.get("argv")
    if (
        not isinstance(value, list) or not value
        or any(not isinstance(item, str) or "\0" in item for item in value)
    ):
        raise SupervisorError("runtime.command_invalid")
    return list(value)


def _environment(request: dict[str, object]) -> dict[str, str]:
    value = request.get("environment")
    if not isinstance(value, dict) or "PATH" not in value:
        raise SupervisorError("runtime.environment_invalid")
    result: dict[str, str] = {}
    for key, item in value.items():
        if not isinstance(key, str) or not isinstance(item, str) or "\0" in item:
            raise SupervisorError("runtime.environment_invalid")
        result[key] = item
    return result


def _credential_environment(
    request: dict[str, object],
) -> dict[str, str]:
    raw_keys = request.get("credential_environment_keys", [])
    if (not isinstance(raw_keys, list)
            or any(not isinstance(key, str) for key in raw_keys)):
        raise SupervisorError("credentials.request_invalid")
    descriptor = os.environ.pop(credentials_mod.FD_ENV, None)
    if not raw_keys:
        if descriptor is not None:
            raise SupervisorError("credentials.pipe_unexpected")
        return {}
    if descriptor is None:
        raise SupervisorError("credentials.pipe_missing")
    try:
        fd = int(descriptor)
        return credentials_mod.read_pipe(fd, raw_keys)
    except (OSError, ValueError, credentials_mod.CredentialTransportError) as exc:
        raise SupervisorError(
            getattr(exc, "code", "credentials.pipe_invalid")) from exc
    finally:
        try:
            os.close(int(descriptor))
        except (OSError, ValueError):
            pass


def _positive(request: dict[str, object], field: str, *, maximum: float) -> float:
    value = request.get(field)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise SupervisorError("runtime.request_field_invalid")
    observed = float(value)
    if not 0 < observed <= maximum:
        raise SupervisorError("runtime.request_field_invalid")
    return observed


def _control_action(path: Path) -> str | None:
    if not path.is_file():
        return None
    try:
        control = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    action = control.get("action") if isinstance(control, dict) else None
    return action if action in ("cancel",) else None


def _terminate_group(process: subprocess.Popen[bytes]) -> int:
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except ProcessLookupError:
        return int(process.wait())
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        process.poll()
        if not _group_alive(process.pid):
            return int(process.wait())
        time.sleep(0.02)
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    code = int(process.wait(timeout=2))
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        if not _group_alive(process.pid):
            return code
        time.sleep(0.02)
    raise SupervisorError("runtime.provider_group_survived")


def _group_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _validate_provider_group(process: subprocess.Popen[bytes]) -> None:
    """Validate the new session without rejecting an already-finished child.

    Very short commands can exit between ``Popen`` returning and ``getpgid``.
    On macOS that makes ``getpgid`` raise ``ProcessLookupError`` even though
    the command completed normally. A still-running child must remain the
    leader of its own group; a terminal child is validated by its exit and
    dead-group observations below.
    """
    try:
        observed = os.getpgid(process.pid)
    except ProcessLookupError:
        if process.poll() is None:
            raise SupervisorError("runtime.provider_group_invalid")
        return
    if observed != process.pid:
        raise SupervisorError("runtime.provider_group_invalid")


def _write_outcome(path: Path, **payload: object) -> None:
    payload["observed_at"] = _utc_now()
    _write_atomic(path, json.dumps(payload, sort_keys=True).encode("utf-8"))


def _write_exit(path: Path, code: int) -> None:
    _write_atomic(path, str(int(code)).encode("ascii"))


def _write_atomic(path: Path, data: bytes) -> None:
    temporary = path.with_suffix(path.suffix + ".tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(descriptor, "wb") as target:
            target.write(data)
            target.flush()
            os.fsync(target.fileno())
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


if __name__ == "__main__":
    raise SystemExit(main())
