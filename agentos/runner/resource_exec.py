"""Apply a validated resource plan, acknowledge it, then exec the provider."""

from __future__ import annotations

import json
import os
import sys

from .resources import ResourceLimitError, preexec, validate_applied


LIMITS_ENV = "AGENTOS_APPLIED_RESOURCE_LIMITS"
READY_FD_ENV = "AGENTOS_RESOURCE_READY_FD"
PROVIDER_PYTHONPATH_ENV = "AGENTOS_RESOURCE_PROVIDER_PYTHONPATH"


def main(argv: list[str] | None = None) -> int:
    values = list(sys.argv[1:] if argv is None else argv)
    if len(values) < 2 or values[0] != "--":
        return 64
    environment = dict(os.environ)
    raw = environment.pop(LIMITS_ENV, None)
    descriptor = environment.pop(READY_FD_ENV, None)
    provider_pythonpath = environment.pop(PROVIDER_PYTHONPATH_ENV, None)
    if raw is None or descriptor is None or provider_pythonpath is None:
        return 64
    try:
        applied = validate_applied(json.loads(raw))
        ready_fd = int(descriptor)
        preexec(applied)()
        message = json.dumps(
            applied, sort_keys=True, separators=(",", ":")).encode("utf-8")
        os.write(ready_fd, message)
        os.close(ready_fd)
        restored_pythonpath = json.loads(provider_pythonpath)
        if restored_pythonpath is None:
            environment.pop("PYTHONPATH", None)
        elif isinstance(restored_pythonpath, str):
            environment["PYTHONPATH"] = restored_pythonpath
        else:
            return 64
        os.execve(values[1], values[1:], environment)
    except (OSError, ValueError, json.JSONDecodeError, ResourceLimitError):
        return 125
    return 125


if __name__ == "__main__":
    raise SystemExit(main())
