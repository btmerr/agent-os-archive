#!/usr/bin/env python3
"""Install or remove the independent infrastructure watchdog LaunchAgent.

The watchdog (tools/infra_watchdog.py) runs one read-only observation tick
every 2 minutes from the deployed checkout, entirely outside the serve
process, so a dead or wedged serve cannot silence its own alarm. Installing
it also retires the interim frontdoor tripwire (recovery plan P0.5), which
it supersedes — build, flip, and delete in one step.
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import plistlib
import subprocess
import sys

LABEL = "com.brian.agentos.infra-watchdog"
TRIPWIRE_LABEL = "com.brian.agentos.frontdoor-tripwire"
STATE_ROOT = Path.home() / ".local" / "state" / "agent-os-v1"
INTERVAL_SECONDS = 120


def _launch_agents_dir() -> Path:
    return Path.home() / "Library" / "LaunchAgents"


def _bootout(label: str) -> None:
    subprocess.run(
        ["launchctl", "bootout", f"gui/{os.getuid()}/{label}"],
        capture_output=True)


def remove() -> None:
    _bootout(LABEL)
    plist = _launch_agents_dir() / f"{LABEL}.plist"
    if plist.exists():
        plist.unlink()
        print(f"removed {plist}")
    print(f"{LABEL} removed")


def retire_tripwire() -> None:
    """Delete the interim P0.5 tripwire this watchdog replaces."""
    _bootout(TRIPWIRE_LABEL)
    plist = _launch_agents_dir() / f"{TRIPWIRE_LABEL}.plist"
    script = STATE_ROOT / "tripwire" / "frontdoor-tripwire.sh"
    for path in (plist, script):
        if path.exists():
            path.unlink()
            print(f"retired {path}")


def launch_agent(checkout: Path) -> dict:
    script = checkout / "tools" / "infra_watchdog.py"
    if not script.exists():
        raise SystemExit(f"watchdog script not found: {script}")
    log_dir = STATE_ROOT / "logs"
    return {
        "Label": LABEL,
        "ProgramArguments": [
            sys.executable, "-B", str(script), "--tick"],
        "WorkingDirectory": str(checkout),
        "StartInterval": INTERVAL_SECONDS,
        "RunAtLoad": True,
        "Umask": 0o077,
        "ProcessType": "Standard",
        "StandardOutPath": str(log_dir / "infra-watchdog.log"),
        "StandardErrorPath": str(log_dir / "infra-watchdog.error.log"),
        "EnvironmentVariables": {"PATH": os.environ.get(
            "PATH", "/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin")},
    }


def install(checkout: Path) -> None:
    log_dir = STATE_ROOT / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    plist = launch_agent(checkout)
    agents_dir = _launch_agents_dir()
    agents_dir.mkdir(parents=True, exist_ok=True)
    plist_path = agents_dir / f"{LABEL}.plist"
    _bootout(LABEL)
    with open(plist_path, "wb") as fh:
        plistlib.dump(plist, fh)
    result = subprocess.run(
        ["launchctl", "bootstrap", f"gui/{os.getuid()}", str(plist_path)],
        capture_output=True, text=True)
    if result.returncode != 0:
        raise SystemExit(f"launchctl bootstrap failed: {result.stderr}")
    retire_tripwire()
    print(f"installed {LABEL}: every {INTERVAL_SECONDS}s, "
          f"script {checkout / 'tools' / 'infra_watchdog.py'}, "
          f"log {log_dir / 'infra-watchdog.log'}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--checkout", type=Path,
        default=Path.home() / "agent-os-v1",
        help="deployed checkout the LaunchAgent runs from")
    parser.add_argument("--remove", action="store_true")
    args = parser.parse_args()
    if args.remove:
        remove()
    else:
        install(args.checkout.resolve())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
