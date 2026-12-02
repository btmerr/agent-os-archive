#!/usr/bin/env python3
"""Install or remove the private rolling factory-report LaunchAgent."""

from __future__ import annotations

import sys

if __name__ == "__main__" and not sys.flags.safe_path:
    sys.path.pop(0)

import argparse
import os
from pathlib import Path
import plistlib
import subprocess

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools.launch_agent_install import activate


LABEL = "com.brian.agentos.factory-report"
REFRESH_INTERVAL_SECONDS = 24 * 60 * 60
DEFAULT_STATE_ROOT = Path.home() / ".local" / "state" / "agent-os-v1"


def plist_path(home: Path) -> Path:
    return home / "Library" / "LaunchAgents" / f"{LABEL}.plist"


def launch_agent(checkout: Path, python: Path, state_root: Path,
                 *, interval: int = REFRESH_INTERVAL_SECONDS,
                 env: dict | None = None) -> dict:
    script = checkout / "tools" / "graphmart.py"
    if not script.is_file():
        raise SystemExit(f"graphmart script not found: {script}")
    if interval <= 0:
        raise SystemExit("factory report interval must be positive")
    logs = state_root / "logs"
    source = os.environ if env is None else env
    return {
        "Label": LABEL,
        "ProgramArguments": [
            str(python), "-B", str(script), "refresh",
            "--state-root", str(state_root),
        ],
        "WorkingDirectory": str(checkout),
        "StartInterval": interval,
        "RunAtLoad": True,
        "ProcessType": "Background",
        "StandardOutPath": str(logs / "factory-report.log"),
        "StandardErrorPath": str(logs / "factory-report.error.log"),
        "Umask": 0o077,
        "EnvironmentVariables": {
            "PATH": source.get(
                "PATH", "/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin"),
            "PYTHONDONTWRITEBYTECODE": "1",
        },
    }


def _bootout(label: str) -> None:
    subprocess.run(
        ["launchctl", "bootout", f"gui/{os.getuid()}/{label}"],
        capture_output=True, check=False)


def _bootstrap(path: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["launchctl", "bootstrap", f"gui/{os.getuid()}", str(path)],
        capture_output=True, text=True, check=False)


def install(checkout: Path, python: Path, state_root: Path) -> None:
    agent = launch_agent(checkout, python, state_root)
    logs = state_root / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    path = plist_path(Path.home())
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".plist.tmp")
    prior = path.read_bytes() if path.is_file() else None
    try:
        with temporary.open("wb") as handle:
            plistlib.dump(agent, handle)
        _bootout(LABEL)
        activate(temporary, path, prior, _bootstrap)
    finally:
        temporary.unlink(missing_ok=True)
    print(f"installed {LABEL}: every {REFRESH_INTERVAL_SECONDS}s "
          f"from {checkout}")


def remove() -> None:
    _bootout(LABEL)
    path = plist_path(Path.home())
    if path.exists():
        path.unlink()
        print(f"removed {path}")
    print(f"{LABEL} removed")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--remove", action="store_true")
    parser.add_argument("--state-root", type=Path, default=DEFAULT_STATE_ROOT)
    parser.add_argument("--checkout", type=Path)
    parser.add_argument("--python", type=Path,
                        default=Path(sys.executable).resolve())
    args = parser.parse_args(argv)
    if args.remove:
        remove()
        return 0
    state = args.state_root.expanduser().resolve()
    checkout = (args.checkout or state / "deploy-checkout").expanduser().resolve()
    install(checkout, args.python.expanduser().resolve(), state)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
