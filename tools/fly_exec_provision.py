#!/usr/bin/env python3
"""Provision the Fly engine worker apps (docs/OPERATIONS.md, "Fly engine workers").

For each named engine, or all six with ``--all``, this tool:

1. creates the app ``agentos-exec-<engine>`` in the ``personal`` org if absent;
2. creates its volume ``engine_home`` (region lax, 10 GB) if absent; it
   holds the engine's login and, under ``/data/agentos``, the repository
   mirror with its runs and worktrees (they survive a Machine restart);
3. deploys ``fly.exec.toml`` with ``--env AGENTOS_EXEC_ENGINE=<engine>`` from
   one prebuilt image (``--image``), so the image is built once for all apps;
4. stops the app's Machine, so it costs only storage while idle;
5. prints the ``hosts.json`` entry (kind ``fly``) the core needs. It never
   writes ``hosts.json``.

Every step is safe to repeat. A repeated deploy also applies secrets the
owner staged since the last one. The Fly API token is read from
``<state root>/fly-api-token`` into the flyctl process environment
(``FLY_API_TOKEN``) only: never an argv, never printed, and redacted from
any flyctl output this tool shows. ``--dry-run`` prints the flyctl commands
and reads no token. Any app name other than ``agentos-exec-<engine>`` for the
six engines is refused before any command runs.

Usage:
    python3 tools/fly_exec_provision.py --image registry.fly.io/agentos-exec-claude:worker-<commit> --all
    python3 tools/fly_exec_provision.py --image <ref> codex kimi --dry-run
"""

from __future__ import annotations

import argparse
from collections.abc import Callable, Sequence
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tomllib

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

ENGINES = ("claude", "codex", "grok", "kimi", "opencode", "muse")
APP_PREFIX = "agentos-exec-"
ALLOWED_APPS = frozenset(APP_PREFIX + engine for engine in ENGINES)
ORG = "personal"
REGION = "lax"
VOLUME_NAME = "engine_home"
VOLUME_SIZE_GB = 10
CONFIG = "fly.exec.toml"
TOKEN_FILENAME = "fly-api-token"
#: On the volume, so the mirror, runs and worktrees outlive a restart. An
#: existing row may still name the root filesystem (/srv/agentos/repository).
REPOSITORY_PATH = "/data/agentos/repository"
_IMAGE_ARGUMENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/:@-]*$")
_PINNED_IMAGE = re.compile(r"^\S+@sha256:[0-9a-f]{64}$")
# Fly presets are shared-cpu-Nx and performance-Nx (no "-cpu-").
_VM_SIZE = re.compile(r"^(shared|performance)(?:-cpu)?-([0-9]+)x$")
_MEMORY = re.compile(r"^([0-9]+)(gb|mb)$")

Runner = Callable[..., subprocess.CompletedProcess]


class ProvisionError(RuntimeError):
    """A refusal or a failed flyctl step; the message never holds the token."""


def app_for(target: str) -> tuple[str, str]:
    """``(engine, app)`` for an engine name or a full app name; refuses others."""
    app = target if target.startswith(APP_PREFIX) else APP_PREFIX + target
    if app not in ALLOWED_APPS:
        raise ProvisionError(
            f"refused: {target!r} is not one of {', '.join(sorted(ALLOWED_APPS))}")
    return app[len(APP_PREFIX):], app


def machine_size(config_path: Path) -> dict:
    """The Machine size in the hosts.json shape, read from fly.exec.toml."""
    config = tomllib.loads(config_path.read_text(encoding="utf-8"))
    vm = config["vm"][0]
    size, memory = _VM_SIZE.fullmatch(vm["size"]), _MEMORY.fullmatch(vm["memory"])
    if size is None or memory is None:
        raise ProvisionError(f"unsupported [[vm]] in {config_path.name}: {vm}")
    megabytes = int(memory.group(1)) * (1024 if memory.group(2) == "gb" else 1)
    return {"cpu_kind": size.group(1), "cpus": int(size.group(2)), "memory_mb": megabytes}


def _field(row: dict, *names: str):
    for name in names:
        if name in row:
            return row[name]
    return None


class Fly:
    """flyctl, with the token in the child environment only."""

    def __init__(self, *, flyctl: str, token: str | None, runner: Runner,
                 dry_run: bool, out: Callable[[str], object]) -> None:
        self._flyctl, self._token, self._runner = flyctl, token, runner
        self.dry_run, self._out = dry_run, out

    def _environment(self) -> dict[str, str]:
        environment = {key: os.environ[key] for key in ("PATH", "HOME") if key in os.environ}
        environment["FLY_NO_UPDATE_CHECK"] = "1"
        if self._token:
            environment["FLY_API_TOKEN"] = self._token
        return environment

    def redact(self, text: object) -> str:
        value = str(text or "")
        return value.replace(self._token, "<redacted>") if self._token else value

    def run(self, *arguments: str, mutate: bool, note: str = "") -> str:
        argv = [self._flyctl, *arguments]
        if mutate:
            self._out("+ " + shlex.join(argv) + (f"  # {note}" if note and self.dry_run else ""))
        if self.dry_run:
            return ""
        completed = self._runner(argv, cwd=str(ROOT), env=self._environment(),
                                 capture_output=True, text=True, check=False,
                                 stdin=subprocess.DEVNULL)
        if completed.returncode != 0:
            detail = self.redact((completed.stderr or completed.stdout or "").strip())[-2000:]
            raise ProvisionError(
                f"{shlex.join(argv)} exited {completed.returncode}: {detail}")
        return self.redact(completed.stdout or "")

    def rows(self, *arguments: str) -> list[dict]:
        if self.dry_run:
            self._out("  (query) " + shlex.join([self._flyctl, *arguments]))
            return []
        text = self.run(*arguments, mutate=False)
        try:
            rows = json.loads(text or "[]")
        except ValueError:
            raise ProvisionError(f"{shlex.join(arguments)} did not return JSON") from None
        if not isinstance(rows, list):
            raise ProvisionError(f"{shlex.join(arguments)} did not return a list")
        return [row for row in rows if isinstance(row, dict)]


def _volumes(fly: Fly, app: str) -> list[dict]:
    return [row for row in fly.rows("volumes", "list", "--app", app, "--json")
            if _field(row, "name", "Name") == VOLUME_NAME
            and str(_field(row, "state", "State") or "").lower() not in ("destroyed", "pending_destroy")]


def _machines(fly: Fly, app: str) -> list[dict]:
    return [row for row in fly.rows("machine", "list", "--app", app, "--json")
            if str(_field(row, "state", "State") or "") != "destroyed"]


def host_entry(engine: str, app: str, *, machine: str, volume: str, image: str,
               size: dict, repository_path: str = REPOSITORY_PATH) -> dict:
    """The hosts.json entry for one worker app, checked by the core's own parser."""
    entry = {
        "name": f"fly-{engine}", "kind": "fly", "repository_path": repository_path,
        "engines": [engine], "engine_slots": {engine: 1},
        "os": "linux", "architecture": "x86_64", "version": "0", "capabilities": [],
        "fly": {"app": app, "machine": machine, "volume": volume, "region": REGION,
                "image": image, "size": size},
    }
    from agentos.runner.remote import RemoteHost
    RemoteHost.from_dict(entry)
    return entry


def provision(engine: str, app: str, *, fly: Fly, image: str, config: Path,
              existing_apps: set[str], size: dict, out: Callable[[str], object]) -> dict | None:
    """Run steps 1-4 for one app and return its hosts.json entry (None on a dry run)."""
    out(f"== {app}")
    if app not in existing_apps:
        fly.run("apps", "create", app, "--org", ORG, mutate=True, note="if absent")
    else:
        out(f"  app {app} exists")
    volumes = _volumes(fly, app)
    if len(volumes) > 1:
        raise ProvisionError(f"{app} has {len(volumes)} {VOLUME_NAME} volumes; keep one")
    if not volumes:
        fly.run("volumes", "create", VOLUME_NAME, "--app", app, "--region", REGION,
                "--size", str(VOLUME_SIZE_GB), "--yes", mutate=True, note="if absent")
        volumes = _volumes(fly, app)
    else:
        out(f"  volume {VOLUME_NAME} exists")
    fly.run("deploy", "--config", config.name, "--app", app, "--image", image,
            "--env", f"AGENTOS_EXEC_ENGINE={engine}", "--ha=false", "--no-public-ips",
            "--yes", mutate=True)
    machines = _machines(fly, app)
    for row in machines:
        if str(_field(row, "state", "State") or "") in ("started", "starting"):
            fly.run("machine", "stop", str(_field(row, "id", "ID")), "--app", app, mutate=True)
    if fly.dry_run:
        out(f"  (then: stop every started Machine of {app})")
        return None
    if len(machines) != 1 or len(volumes) != 1:
        raise ProvisionError(
            f"{app} has {len(machines)} Machines and {len(volumes)} volumes; "
            "hosts.json needs exactly one of each")
    machine = machines[0]
    from agentos.runner.fly_exec import machine_image
    observed = machine_image({"config": _field(machine, "config", "Config") or {},
                              "image_ref": _field(machine, "image_ref", "ImageRef") or {}})
    if not _PINNED_IMAGE.fullmatch(observed):
        raise ProvisionError(
            f"{app}'s Machine runs {observed!r}, which is not pinned by digest; "
            "hosts.json requires an image@sha256 reference")
    return host_entry(engine, app, machine=str(_field(machine, "id", "ID")),
                      volume=str(_field(volumes[0], "id", "ID")), image=observed, size=size)


def read_token(path: Path) -> str:
    try:
        token = path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise ProvisionError(f"no readable Fly API token at {path} ({exc.strerror})") from None
    if not token:
        raise ProvisionError(f"the Fly API token file is empty: {path}")
    return token


def main(argv: Sequence[str] | None = None, *, runner: Runner = subprocess.run,
         token_path: Path | None = None, out: Callable[[str], object] = print,
         err: Callable[[str], object] = lambda line: print(line, file=sys.stderr)) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    parser.add_argument("targets", nargs="*", help="engine or app names")
    parser.add_argument("--all", action="store_true", help="all six engines")
    parser.add_argument("--image", required=True,
                        help="the prebuilt worker image reference to deploy")
    parser.add_argument("--dry-run", action="store_true",
                        help="print the flyctl commands; read no token, change nothing")
    parser.add_argument("--flyctl", default="fly")
    args = parser.parse_args(argv)
    try:
        if bool(args.targets) == args.all:
            raise ProvisionError("name one or more engines, or pass --all")
        selected = [app_for(target) for target in (ENGINES if args.all else args.targets)]
        if not _IMAGE_ARGUMENT.fullmatch(args.image):
            raise ProvisionError(f"refused image reference {args.image!r}")
        config = ROOT / CONFIG
        size = machine_size(config)
        if args.dry_run:
            token = None
        else:
            from agentos.paths import state_root
            token = read_token(token_path or state_root() / TOKEN_FILENAME)
        fly = Fly(flyctl=args.flyctl, token=token, runner=runner,
                  dry_run=args.dry_run, out=out)
        existing = {str(_field(row, "Name", "name")) for row in
                    fly.rows("apps", "list", "--org", ORG, "--json")}
        entries = []
        for engine, app in dict.fromkeys(selected):
            entry = provision(engine, app, fly=fly, image=args.image, config=config,
                              existing_apps=existing, size=size, out=out)
            if entry is not None:
                entries.append(entry)
    except ProvisionError as exc:
        err(f"fly_exec_provision: {exc}")
        return 2
    if entries:
        out("hosts.json entries (add them to the core's hosts.json yourself):")
        out(json.dumps(entries, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
