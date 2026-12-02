#!/usr/bin/env python3
"""Install, run, or remove the private corpus-refresh LaunchAgent."""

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


LABEL = "com.brian.agentos.corpus-refresh"
REFRESH_INTERVAL_SECONDS = 24 * 60 * 60
DEFAULT_STATE_ROOT = Path.home() / ".local" / "state" / "agent-os-v1"
REPO = Path(__file__).resolve().parents[1]


def plist_path(home: Path) -> Path:
    return home / "Library" / "LaunchAgents" / f"{LABEL}.plist"


def _git(checkout: Path, *argv: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(checkout), *argv],
                          capture_output=True, text=True, check=False)


def follow_main(checkout: Path) -> int:
    """Move a dedicated, clean checkout to the newest origin/main."""
    status = _git(checkout, "status", "--porcelain", "--untracked-files=no")
    if status.returncode != 0 or status.stdout.strip():
        print(f"refusing to move {checkout}: local changes or no git status "
              f"({status.stderr.strip()})", file=sys.stderr)
        return 2
    for argv in (("fetch", "--quiet", "origin", "main"),
                 ("checkout", "--quiet", "--detach", "FETCH_HEAD")):
        result = _git(checkout, *argv)
        if result.returncode != 0:
            print(f"git {' '.join(argv)} failed: {result.stderr.strip()}",
                  file=sys.stderr)
            return 2
    head = _git(checkout, "log", "-1", "--format=%H %cI")
    print(f"checkout at origin/main {head.stdout.strip()}", flush=True)
    return 0


def refresh_once(checkout: Path, python: Path, db_path: Path,
                 *, follow: bool = False) -> int:
    """Rebuild from tracked sources, then report freshness failures."""
    if follow and (moved := follow_main(checkout)) != 0:
        return moved
    script = checkout / "tools" / "corpus.py"
    if not script.is_file():
        print(f"corpus script not found: {script}", file=sys.stderr)
        return 2
    db_path.parent.mkdir(parents=True, exist_ok=True)
    build = subprocess.run(
        [str(python), "-B", str(script), "build", "--db", str(db_path)],
        cwd=checkout, check=False,
    )
    if build.returncode != 0:
        print("corpus build failed", file=sys.stderr)
        return build.returncode
    doctor = subprocess.run(
        [str(python), "-B", str(script), "doctor", "--db", str(db_path)],
        cwd=checkout, check=False,
    )
    if doctor.returncode != 0:
        print("corpus doctor found stale or invalid sources", file=sys.stderr)
    return doctor.returncode


def launch_agent(checkout: Path, python: Path, state_root: Path,
                 *, interval: int = REFRESH_INTERVAL_SECONDS,
                 follow: bool = False) -> dict:
    installer = checkout / "tools" / "install-corpus-refresh.py"
    corpus = checkout / "tools" / "corpus.py"
    if not installer.is_file() or not corpus.is_file():
        raise SystemExit(f"corpus refresh tools not found in {checkout}")
    if interval <= 0:
        raise SystemExit("corpus refresh interval must be positive")
    logs = state_root / "logs"
    return {
        "Label": LABEL,
        "ProgramArguments": [
            str(python), "-B", str(installer), "--run",
            "--checkout", str(checkout),
            "--state-root", str(state_root),
            *(["--follow-main"] if follow else []),
        ],
        "WorkingDirectory": str(checkout),
        "StartInterval": interval,
        "RunAtLoad": True,
        "Umask": 0o077,
        "ProcessType": "Background",
        "StandardOutPath": str(logs / "corpus-refresh.log"),
        "StandardErrorPath": str(logs / "corpus-refresh.error.log"),
        "EnvironmentVariables": {
            "PYTHONDONTWRITEBYTECODE": "1",
        },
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
            *, interval: int = REFRESH_INTERVAL_SECONDS,
            follow: bool = False) -> None:
    agent = launch_agent(
        checkout, python, state_root, interval=interval, follow=follow)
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
    parser.add_argument("--python", type=Path,
                        default=Path(sys.executable).resolve())
    parser.add_argument("--interval", type=int,
                        default=REFRESH_INTERVAL_SECONDS)
    parser.add_argument(
        "--follow-main", action="store_true",
        help="before each run, move this dedicated clean checkout to origin/main")
    args = parser.parse_args(argv)
    if args.remove:
        remove()
        return 0
    state = args.state_root.expanduser().resolve()
    checkout = args.checkout.expanduser().resolve()
    python = args.python.expanduser().resolve()
    if args.run:
        return refresh_once(checkout, python, state / "corpus.db",
                            follow=args.follow_main)
    install(checkout, python, state, interval=args.interval,
            follow=args.follow_main)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
