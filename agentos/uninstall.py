"""Remove Agent OS from a host while keeping its history (roadmap E22).

``agentos uninstall`` stops and removes the Agent OS LaunchAgents in the
current HOME, then renames the state root to a dated sibling archive. The
rename keeps every file byte for byte: nothing inside the state root is
copied, deleted or rewritten, so a sealed checkpoint in the archive still
passes ``agentos checkpoint verify`` at its archived path. Without ``--yes``
it only prints the plan. It refuses, before any change, while something
listens on the serve port or when the archive path already exists. It never
exports a checkpoint, touches PostgreSQL, or deletes the checkout or .venv.
"""

from __future__ import annotations

from datetime import datetime, timezone
import os
from pathlib import Path
import shutil
import subprocess
import sys

from . import paths
from .setup_readiness import SERVE_PORT, _port_free

LABELS = tuple(f"com.brian.agentos.{name}" for name in (
    "continuous-deploy", "infra-watchdog", "frontdoor-tripwire",
    "analytics-refresh", "corpus-refresh", "factory-report"))
ARCHIVE_STAMP = "%Y%m%dT%H%M%SZ"


def launch_agents(home=None):
    """The Agent OS LaunchAgent plists present under HOME, in label order."""
    directory = Path(home or Path.home()) / "Library" / "LaunchAgents"
    return [directory / f"{label}.plist" for label in LABELS
            if (directory / f"{label}.plist").exists()]


def archive_path(root, now=None):
    moment = now or datetime.now(timezone.utc)
    root = Path(root)
    return root.with_name(f"{root.name}.archive-{moment.astimezone(timezone.utc):{ARCHIVE_STAMP}}")


def plan(*, home=None, root=None, now=None, port_free=None):
    """What uninstall would stop, remove and archive, and why it would refuse."""
    root = Path(root or paths.state_root())
    archive = archive_path(root, now)
    refusals = []
    if not (port_free or _port_free)(SERVE_PORT):
        refusals.append(f"127.0.0.1:{SERVE_PORT} is in use; stop agentos serve first.")
    if root.exists() and os.path.lexists(archive):
        refusals.append(f"The archive path {archive} already exists.")
    return {"plists": launch_agents(home), "state_root": root,
            "archive": archive if root.exists() else None, "refusals": refusals}


def _bootout(plist, run, which):
    if which("launchctl"):
        try:
            run(["launchctl", "bootout", f"gui/{os.getuid()}", str(plist)],
                capture_output=True, text=True, check=False)
        except (OSError, subprocess.SubprocessError):
            pass


def uninstall(*, yes=False, home=None, root=None, now=None, run=subprocess.run,
              which=shutil.which, port_free=None, out=None):
    """Print the plan; with ``yes``, carry it out. Returns the exit code."""
    out = out or sys.stdout
    steps = plan(home=home, root=root, now=now, port_free=port_free)
    for plist in steps["plists"]:
        print(f"Stop and remove LaunchAgent {plist}", file=out)
    if not steps["plists"]:
        print("No Agent OS LaunchAgents are installed.", file=out)
    if steps["archive"] is None:
        print(f"No state root at {steps['state_root']}; nothing to archive.", file=out)
    else:
        print(f"Archive state root {steps['state_root']} -> {steps['archive']}", file=out)
    if steps["refusals"]:
        for reason in steps["refusals"]:
            print(f"Refused: {reason}", file=out)
        print("Nothing changed.", file=out)
        return 1
    if not yes:
        print("Nothing changed. Run agentos uninstall --yes to do this. "
              "History is archived, never deleted.", file=out)
        return 0
    for plist in steps["plists"]:
        _bootout(plist, run, which)
        plist.unlink(missing_ok=True)
        print(f"Removed {plist}", file=out)
    if steps["archive"] is not None:
        try:
            os.rename(steps["state_root"], steps["archive"])
        except OSError as exc:
            print(f"Could not archive {steps['state_root']}: {exc}", file=out)
            return 1
        print(f"Archived state root: {steps['archive']}", file=out)
    print("Agent OS is uninstalled. The checkout and its .venv are untouched.", file=out)
    return 0


def add_cli(sub):
    command = sub.add_parser(
        "uninstall", help="remove the Agent OS LaunchAgents and archive the state root")
    command.add_argument("--yes", action="store_true",
                         help="carry out the plan; without it nothing changes")


def cli(args, out=None):
    return uninstall(yes=args.yes, out=out)
