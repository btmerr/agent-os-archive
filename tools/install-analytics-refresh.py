#!/usr/bin/env python3
"""Install, run, or remove the weekly analytics-refresh LaunchAgent."""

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


LABEL = "com.brian.agentos.analytics-refresh"
REFRESH_INTERVAL_SECONDS = 7 * 24 * 60 * 60
DEFAULT_STATE_ROOT = Path.home() / ".local" / "state" / "agent-os-v1"
REPO = Path(__file__).resolve().parents[1]


def plist_path(home: Path) -> Path:
    return home / "Library" / "LaunchAgents" / f"{LABEL}.plist"


def refresh_once(checkout: Path, python: Path, state_root: Path) -> int:
    """Rebuild both advisory analytics artifacts in dependency order."""
    if not (checkout / "agentos" / "__main__.py").is_file():
        print(f"agentos checkout not found: {checkout}", file=sys.stderr)
        return 2
    environment = {**os.environ, "AGENTOS_STATE_ROOT": str(state_root)}
    commands = (
        [str(python), "-m", "agentos", "phase-dwell", "rebuild"],
        [str(python), "-m", "agentos", "failures", "rebuild"],
    )
    for command in commands:
        result = subprocess.run(
            command, cwd=checkout, env=environment, check=False)
        if result.returncode != 0:
            print(
                f"analytics rebuild failed: {' '.join(command[3:])}",
                file=sys.stderr,
            )
            return result.returncode
    return 0


def launch_agent(checkout: Path, python: Path, state_root: Path,
                 *, interval: int = REFRESH_INTERVAL_SECONDS) -> dict:
    installer = checkout / "tools" / "install-analytics-refresh.py"
    if not installer.is_file():
        raise SystemExit(f"analytics refresh installer not found: {installer}")
    if interval <= 0:
        raise SystemExit("analytics refresh interval must be positive")
    logs = state_root / "logs"
    return {
        "Label": LABEL,
        "ProgramArguments": [
            str(python), "-B", str(installer), "--run",
            "--checkout", str(checkout),
            "--state-root", str(state_root),
        ],
        "WorkingDirectory": str(checkout),
        "StartInterval": interval,
        "RunAtLoad": True,
        "Umask": 0o077,
        "ProcessType": "Background",
        "StandardOutPath": str(logs / "analytics-refresh.log"),
        "StandardErrorPath": str(logs / "analytics-refresh.error.log"),
        "EnvironmentVariables": {"PYTHONDONTWRITEBYTECODE": "1"},
    }


def _bootout(label: str) -> None:
    subprocess.run(
        ["launchctl", "bootout", f"gui/{os.getuid()}/{label}"],
        capture_output=True, check=False,
    )


def _bootstrap(path: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["launchctl", "bootstrap", f"gui/{os.getuid()}", str(path)],
        capture_output=True, text=True, check=False,
    )


def install(checkout: Path, python: Path, state_root: Path,
            *, interval: int = REFRESH_INTERVAL_SECONDS) -> None:
    agent = launch_agent(checkout, python, state_root, interval=interval)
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
    print(f"installed {LABEL}: every {interval}s from {checkout}")


def remove() -> None:
    _bootout(LABEL)
    path = plist_path(Path.home())
    if path.exists():
        path.unlink()
        print(f"removed {path}")
    print(f"{LABEL} removed")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--run", action="store_true")
    mode.add_argument("--remove", action="store_true")
    parser.add_argument("--state-root", type=Path, default=DEFAULT_STATE_ROOT)
    parser.add_argument("--checkout", type=Path, default=REPO)
    # Never resolve the interpreter: a virtual environment's python is a
    # symlink, and its real target loses the environment's packages
    # (psycopg, which the PostgreSQL graph read needs).
    parser.add_argument("--python", type=Path,
                        default=Path(sys.executable).absolute())
    parser.add_argument("--interval", type=int,
                        default=REFRESH_INTERVAL_SECONDS)
    args = parser.parse_args(argv)
    if args.remove:
        remove()
        return 0
    state = args.state_root.expanduser().resolve()
    checkout = args.checkout.expanduser().resolve()
    python = args.python.expanduser().absolute()
    if args.run:
        return refresh_once(checkout, python, state)
    install(checkout, python, state, interval=args.interval)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
