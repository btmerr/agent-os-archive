"""Fail-closed local executor resource plans for High Assurance launches."""

from __future__ import annotations

from collections.abc import Callable, Mapping
import math
import os
import resource
import subprocess
import sys


SCHEMA = "agentos.runtime-resource-limits.v1"
_MAX_SECONDS = 7 * 24 * 3600
_MAX_PROCESSES = 4096
_MAX_OPEN_FILES = 1_048_576


class ResourceLimitError(RuntimeError):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


def host_supported() -> bool:
    return bool(
        sys.platform == "darwin"
        and all(hasattr(resource, name) for name in (
            "RLIMIT_CPU", "RLIMIT_NPROC", "RLIMIT_NOFILE")))


def requested_limits(
    configured: Mapping[str, object], *, timeout_seconds: float,
) -> dict[str, object]:
    """Bind profile ceilings to the mission's approved duration."""
    if not host_supported():
        raise ResourceLimitError("runtime.resources_unsupported")
    timeout = _number(timeout_seconds, maximum=_MAX_SECONDS)
    cpu_ceiling = _integer(
        configured.get("cpu_seconds_max"), minimum=1, maximum=_MAX_SECONDS)
    processes = _integer(
        configured.get("max_processes"), minimum=1, maximum=_MAX_PROCESSES)
    open_files = _integer(
        configured.get("max_open_files"), minimum=32,
        maximum=_MAX_OPEN_FILES)
    return {
        "schema": SCHEMA,
        "hard_deadline_seconds": timeout,
        "cpu_seconds": min(max(1, math.ceil(timeout)), cpu_ceiling),
        "max_processes": processes,
        "max_open_files": open_files,
        # Darwin has no reliable per-process resident-memory hard limit.
        "memory_bytes": None,
    }


def validate(raw: object) -> dict[str, object]:
    if not isinstance(raw, Mapping) or raw.get("schema") != SCHEMA:
        raise ResourceLimitError("runtime.resources_invalid")
    expected = {
        "schema", "hard_deadline_seconds", "cpu_seconds", "max_processes",
        "max_open_files", "memory_bytes",
    }
    if set(raw) != expected or raw.get("memory_bytes") is not None:
        raise ResourceLimitError("runtime.resources_invalid")
    return {
        "schema": SCHEMA,
        "hard_deadline_seconds": _number(
            raw.get("hard_deadline_seconds"), maximum=_MAX_SECONDS),
        "cpu_seconds": _integer(
            raw.get("cpu_seconds"), minimum=1, maximum=_MAX_SECONDS),
        "max_processes": _integer(
            raw.get("max_processes"), minimum=1, maximum=_MAX_PROCESSES),
        "max_open_files": _integer(
            raw.get("max_open_files"), minimum=32,
            maximum=_MAX_OPEN_FILES),
        "memory_bytes": None,
    }


def applied_limits(raw: object) -> dict[str, object]:
    """Resolve inherited ceilings and the current per-UID process baseline."""
    requested = validate(raw)
    if not host_supported():
        raise ResourceLimitError("runtime.resources_unsupported")
    cpu = int(requested["cpu_seconds"])
    cpu_hard = _clamp_to_inherited_hard(resource.RLIMIT_CPU, cpu + 1)
    cpu_soft = min(cpu, cpu_hard)
    process_ceiling = _uid_process_count() + int(requested["max_processes"])
    process_ceiling = _clamp_to_inherited_hard(
        resource.RLIMIT_NPROC, process_ceiling)
    open_files = _clamp_to_inherited_hard(
        resource.RLIMIT_NOFILE, int(requested["max_open_files"]))
    return {
        "schema": SCHEMA,
        "hard_deadline_seconds": requested["hard_deadline_seconds"],
        "cpu_soft_seconds": cpu_soft,
        "cpu_hard_seconds": cpu_hard,
        "process_ceiling": process_ceiling,
        "process_allowance": requested["max_processes"],
        "open_files": open_files,
        "memory_bytes": None,
    }


def preexec(applied: Mapping[str, object]) -> Callable[[], None]:
    values = validate_applied(applied)

    def apply() -> None:
        resource.setrlimit(
            resource.RLIMIT_CPU,
            (int(values["cpu_soft_seconds"]),
             int(values["cpu_hard_seconds"])))
        process_ceiling = int(values["process_ceiling"])
        resource.setrlimit(
            resource.RLIMIT_NPROC, (process_ceiling, process_ceiling))
        open_files = int(values["open_files"])
        resource.setrlimit(
            resource.RLIMIT_NOFILE, (open_files, open_files))

    return apply


def validate_applied(raw: object) -> dict[str, object]:
    if not isinstance(raw, Mapping) or raw.get("schema") != SCHEMA:
        raise ResourceLimitError("runtime.resources_applied_invalid")
    expected = {
        "schema", "hard_deadline_seconds", "cpu_soft_seconds",
        "cpu_hard_seconds", "process_ceiling", "process_allowance",
        "open_files", "memory_bytes",
    }
    if set(raw) != expected or raw.get("memory_bytes") is not None:
        raise ResourceLimitError("runtime.resources_applied_invalid")
    soft = _integer(
        raw.get("cpu_soft_seconds"), minimum=1, maximum=_MAX_SECONDS)
    hard = _integer(
        raw.get("cpu_hard_seconds"), minimum=soft, maximum=_MAX_SECONDS + 1)
    return {
        "schema": SCHEMA,
        "hard_deadline_seconds": _number(
            raw.get("hard_deadline_seconds"), maximum=_MAX_SECONDS),
        "cpu_soft_seconds": soft,
        "cpu_hard_seconds": hard,
        "process_ceiling": _integer(
            raw.get("process_ceiling"), minimum=1,
            maximum=2 ** 31 - 1),
        "process_allowance": _integer(
            raw.get("process_allowance"), minimum=1,
            maximum=_MAX_PROCESSES),
        "open_files": _integer(
            raw.get("open_files"), minimum=32, maximum=_MAX_OPEN_FILES),
        "memory_bytes": None,
    }


def _uid_process_count() -> int:
    try:
        observed = subprocess.run(
            ["/bin/ps", "-axo", "uid="], capture_output=True, text=True,
            timeout=5, check=False, env={"PATH": "/usr/bin:/bin"})
    except (OSError, subprocess.SubprocessError) as exc:
        raise ResourceLimitError("runtime.process_baseline_unavailable") from exc
    if observed.returncode:
        raise ResourceLimitError("runtime.process_baseline_unavailable")
    uid = os.getuid()
    values = [value.strip() for value in observed.stdout.splitlines()
              if value.strip()]
    try:
        count = sum(1 for value in values if int(value) == uid)
    except ValueError as exc:
        raise ResourceLimitError("runtime.process_baseline_unavailable") from exc
    if count < 1:
        raise ResourceLimitError("runtime.process_baseline_unavailable")
    return count


def _clamp_to_inherited_hard(kind: int, requested: int) -> int:
    _, inherited = resource.getrlimit(kind)
    return requested if inherited == resource.RLIM_INFINITY else min(
        requested, int(inherited))


def _number(value: object, *, maximum: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ResourceLimitError("runtime.resources_invalid")
    observed = float(value)
    if not 0 < observed <= maximum:
        raise ResourceLimitError("runtime.resources_invalid")
    return observed


def _integer(value: object, *, minimum: int, maximum: int) -> int:
    if type(value) is not int or not minimum <= value <= maximum:
        raise ResourceLimitError("runtime.resources_invalid")
    return value
