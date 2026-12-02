#!/usr/bin/env python3
"""Install or remove the per-user Agent OS continuous deploy LaunchAgent."""

from __future__ import annotations

import argparse
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import plistlib
import re
import shutil
import subprocess
import sys


LABEL = "com.brian.agentos.continuous-deploy"
DEPLOY_CHECKOUT_NAME = "deploy-checkout"
ATTESTATION_SCHEMA = 1
POSTURE_PATH = Path(__file__).with_name("deploy_posture.env")
POSTURE_ENV = (
    "AGENTOS_DISABLED_ENGINES",
    "AGENTOS_ENGINE_SLOTS",
    "AGENTOS_REPO_SLOTS",
    "AGENTOS_FLY_GATE_IMAGE",
    "AGENTOS_FLY_GATE_APP",
    "AGENTOS_FLY_GATE_REGION",
    "AGENTOS_FLY_GATE_ALLOW_LOCAL_FALLBACK",
)


#: Operational knobs the serve process inherits through the deployer's
#: environment (agentos/deploy.py copies os.environ). The three posture knobs
#: default from deploy_posture.env; anything set in the INSTALLING shell wins
#: and is baked into the plist. That keeps rollback a real procedure: export
#: the var → re-run this installer → next deploy restarts serve with it.
PASSTHROUGH_ENV = (
    # PATH must reach homebrew tools (node, gh): launchd's default PATH
    # lacks /opt/homebrew/bin and candidate-gate tests spawn them
    # (FileNotFoundError: 'node' blocked every automatic deploy 2026-07-27).
    "PATH",
    # Pin the operator-selected Apple toolchain for launchd and its gate
    # workers; a GUI Xcode lookup can stall in this service context.
    "DEVELOPER_DIR",
    "AGENTOS_POSTGRES_CONFIG",
    "AGENTOS_REPO_SLOTS", "AGENTOS_ENGINE_SLOTS",
    "AGENTOS_BRAIN", "AGENTOS_PUBLIC_URL",
    "AGENTOS_DISABLED_ENGINES", "AGENTOS_ORACLE_EFFORT",
    "AGENTOS_REVIEW_EFFORT", "AGENTOS_BRAIN_TRANSPORT",
    "AGENTOS_BRAIN_MODEL", "AGENTOS_BRAIN_EFFORT",
    "AGENTOS_BRAIN_INTERVAL", "AGENTOS_BRAIN_REPO",
    "AGENTOS_APNS_KEY_PATH", "AGENTOS_APNS_KEY_ID",
    "AGENTOS_APNS_TEAM_ID",
    "AGENTOS_FLY_GATE_IMAGE", "AGENTOS_FLY_GATE_APP",
    "AGENTOS_FLY_GATE_REGION",
    "AGENTOS_FLY_GATE_ALLOW_LOCAL_FALLBACK",
)


def deploy_posture(path: Path = POSTURE_PATH) -> dict[str, str]:
    """Read strict ``NAME=${NAME-default}`` assignments from *path*."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        raise SystemExit(
            f"serve posture file is unreadable: {path}: {exc}") from exc
    values: dict[str, str] = {}
    pattern = re.compile(r"([A-Z][A-Z0-9_]*)=\$\{\1-(.*)\}")
    for line_number, raw in enumerate(lines, 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        match = pattern.fullmatch(line)
        if match is None or match.group(1) not in POSTURE_ENV:
            raise SystemExit(
                f"invalid serve posture entry at {path}:{line_number}")
        name, value = match.groups()
        if name in values or value != value.strip() or "\0" in value:
            raise SystemExit(
                f"invalid serve posture entry at {path}:{line_number}")
        values[name] = value
    return values


def managed_environment(source: dict) -> dict[str, str]:
    values: dict[str, str] = {}
    for name in PASSTHROUGH_ENV:
        value = source.get(name)
        if value is None or value == "":
            continue
        if not isinstance(value, str) or value != value.strip() or "\0" in value:
            raise SystemExit(f"invalid LaunchAgent environment value: {name}")
        if (name == "DEVELOPER_DIR" or name.endswith(("_PATH", "_REPO", "_MIRROR"))) \
                and not Path(value).is_absolute():
            raise SystemExit(f"{name} must be an absolute path")
        values[name] = value
    return values


def resolved_deploy_posture(source: dict, *,
                            path: Path = POSTURE_PATH) -> dict[str, str]:
    """Resolve checked-in posture with the invoking environment winning."""
    values = deploy_posture(path)
    overrides = managed_environment(source)
    for name in POSTURE_ENV:
        if name not in source:
            continue
        if source[name] == "":
            values.pop(name, None)
        elif name in overrides:
            values[name] = overrides[name]
    return values


def launch_agent(repo: Path, python: Path, state_root: Path,
                 interval: int = 60, env: dict | None = None) -> dict:
    logs = state_root / "logs"
    plist = {
        "Label": LABEL,
        "ProgramArguments": [
            str(python), "-B", "-m", "agentos", "deploy-once",
            "--repo", str(repo), "--python", str(python),
            "--state-root", str(state_root),
        ],
        "WorkingDirectory": str(repo),
        "StartInterval": interval,
        "RunAtLoad": True,
        "Umask": 0o077,
        # Background QoS confines the gate to efficiency cores: shards ran
        # 4-5x slower than a foreground run of the same command and
        # starved timing-sensitive suites (five red gates, 2026-07-28).
        "ProcessType": "Standard",
        "StandardOutPath": str(logs / "continuous-deploy.log"),
        "StandardErrorPath": str(logs / "continuous-deploy.error.log"),
    }
    source = env if env is not None else os.environ
    passthrough = managed_environment(source)
    passthrough["PYTHONDONTWRITEBYTECODE"] = "1"
    plist["EnvironmentVariables"] = passthrough
    return plist


def plist_path(home: Path) -> Path:
    return home / "Library" / "LaunchAgents" / f"{LABEL}.plist"


@contextmanager
def deployment_transaction(state_root: Path):
    state_root.mkdir(parents=True, exist_ok=True)
    lock = state_root / "continuous-deploy.lock"
    descriptor = os.open(lock, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise SystemExit(
                "continuous deployment is active; retry installation") from exc
        yield
    finally:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
        finally:
            os.close(descriptor)


def _git(run, repo: Path, *args: str, check: bool = True):
    try:
        result = run(
            ["git", "-C", str(repo), *args],
            check=False, text=True, capture_output=True)
    except OSError as exc:
        raise SystemExit(f"could not inspect Git checkout {repo}: {exc}") from exc
    if check and result.returncode != 0:
        detail = (result.stderr or result.stdout or "unknown Git error").strip()
        raise SystemExit(f"git {' '.join(args)} failed for {repo}: {detail}")
    return result


def _output(run, repo: Path, *args: str) -> str:
    return _git(run, repo, *args).stdout.strip()


def _remove_python_cache_artifacts(target: Path) -> None:
    """Remove only regenerable Python cache artifacts below *target*."""
    try:
        for root, directories, files in os.walk(target, topdown=True,
                                                followlinks=False):
            root_path = Path(root)
            for name in tuple(directories):
                if name != "__pycache__":
                    continue
                directories.remove(name)
                cache = root_path / name
                if cache.is_symlink():
                    cache.unlink()
                else:
                    shutil.rmtree(cache)
            for name in files:
                if name.endswith(".pyc"):
                    (root_path / name).unlink()
    except OSError as exc:
        raise SystemExit(
            f"could not remove Python cache from deployment checkout: {exc}")


def _attested_commit(run, repo: Path, state_file: Path, *,
                     source_common: Path, remote: str,
                     remote_url: str) -> tuple[str, bool]:
    initialized = not state_file.exists()
    if initialized:
        commit = _output(run, repo, "rev-parse", "HEAD")
    else:
        try:
            data = json.loads(state_file.read_text())
            commit = data["deployed_commit"]
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise SystemExit(
                f"deployment state is unreadable: {state_file}: {exc}") from exc
        if not isinstance(commit, str) or not re.fullmatch(r"[0-9a-f]{40}", commit):
            raise SystemExit(
                f"deployment state has an invalid deployed_commit: {state_file}")
        if data.get("schema") is not None:
            expected = {
                "checkout": str(state_file.parent / DEPLOY_CHECKOUT_NAME),
                "source_repository": str(repo),
                "git_common_dir": str(source_common),
                "remote": {"name": remote, "url": remote_url},
            }
            if data.get("schema") != ATTESTATION_SCHEMA or any(
                    data.get(key) != value for key, value in expected.items()):
                raise SystemExit(
                    "deployment state repository attestation does not match")
    _git(run, repo, "cat-file", "-e", f"{commit}^{{commit}}")
    return commit, initialized


def prepare_deploy_checkout(
        repo: Path, state_root: Path, *, remote: str = "origin",
        run=subprocess.run) -> Path:
    """Create or validate the one machine-owned detached deploy worktree."""
    repo, state_root = repo.resolve(), state_root.resolve()
    target = state_root / DEPLOY_CHECKOUT_NAME
    if repo == state_root or repo in state_root.parents:
        raise SystemExit("state root must not be inside the editing checkout")
    if target.is_symlink():
        raise SystemExit(f"deployment checkout must not be a symlink: {target}")

    source_top = Path(
        _output(run, repo, "rev-parse", "--show-toplevel")).resolve()
    if source_top != repo:
        raise SystemExit(f"repository is not its Git worktree root: {repo}")
    source_common = Path(
        _output(
            run, repo, "rev-parse", "--path-format=absolute",
            "--git-common-dir")).resolve()
    remote_url = _output(run, repo, "remote", "get-url", remote)
    if not remote_url:
        raise SystemExit(f"repository remote has no URL: {remote}")

    state_root.mkdir(parents=True, exist_ok=True)
    state_file = state_root / "continuous-deploy.json"
    commit, initialize_state = _attested_commit(
        run, repo, state_file, source_common=source_common,
        remote=remote, remote_url=remote_url)
    if not target.exists():
        _git(
            run, repo, "worktree", "add", "--quiet", "--detach",
            str(target), commit)
    if not target.is_dir():
        raise SystemExit(f"deployment checkout is not a directory: {target}")

    target_top = Path(
        _output(run, target, "rev-parse", "--show-toplevel")).resolve()
    target_common = Path(
        _output(
            run, target, "rev-parse", "--path-format=absolute",
            "--git-common-dir")).resolve()
    if target_top != target or target_common != source_common:
        raise SystemExit(
            "deployment checkout is not the exact registered worktree target")
    if _git(run, target, "symbolic-ref", "--quiet", "HEAD",
            check=False).returncode == 0:
        raise SystemExit("deployment checkout must remain detached")
    if _output(run, target, "remote", "get-url", remote) != remote_url:
        raise SystemExit("deployment checkout remote identity changed")
    target_head = _output(run, target, "rev-parse", "HEAD")
    if target_head != commit:
        raise SystemExit(
            f"deployment checkout is {target_head}, attestation says {commit}")
    _remove_python_cache_artifacts(target)
    if _output(
            run, target, "status", "--porcelain", "--untracked-files=all",
            "--ignored=matching"):
        raise SystemExit("dedicated deployment checkout is dirty")

    temporary = state_file.with_suffix(".tmp")
    temporary.write_text(json.dumps({
        "schema": ATTESTATION_SCHEMA,
        "deployed_commit": commit,
        "checkout": str(target),
        "source_repository": str(repo),
        "git_common_dir": str(source_common),
        "remote": {"name": remote, "url": remote_url},
        "initialized": initialize_state,
    }, indent=2, sort_keys=True) + "\n")
    os.replace(temporary, state_file)
    return target


def _existing_plist(path: Path) -> tuple[bytes | None, dict[str, str]]:
    if not path.exists():
        return None, {}
    try:
        raw = path.read_bytes()
        data = plistlib.loads(raw)
    except (OSError, plistlib.InvalidFileException) as exc:
        raise SystemExit(f"existing LaunchAgent plist is unreadable: {exc}") from exc
    if data.get("Label") != LABEL:
        raise SystemExit("existing LaunchAgent plist has an unexpected label")
    environment = data.get("EnvironmentVariables", {})
    if not isinstance(environment, dict):
        raise SystemExit("existing LaunchAgent environment is malformed")
    return raw, managed_environment(environment)


def _replace_plist(path: Path, data: bytes) -> None:
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        temporary.write_bytes(data)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _restore_launch_agent(
        path: Path, prior_bytes: bytes | None, domain: str, run) -> str:
    """Restore both the prior plist bytes and its loaded launchd state."""
    if prior_bytes is None:
        try:
            # A failed bootstrap may still have loaded the new label.
            run(["launchctl", "bootout", domain, str(path)], check=False,
                text=True, capture_output=True)
        finally:
            path.unlink(missing_ok=True)
        return "new plist removed"
    _replace_plist(path, prior_bytes)
    try:
        run(["launchctl", "bootout", domain, str(path)], check=False,
            text=True, capture_output=True)
        run(["launchctl", "bootstrap", domain, str(path)], check=True,
            text=True, capture_output=True)
    except (OSError, subprocess.CalledProcessError) as exc:
        raise SystemExit(
            "LaunchAgent update failed and prior service could not be "
            f"restored: {exc}") from exc
    return "prior plist restored and re-bootstrapped"


def install(repo: Path, python: Path, state_root: Path, *, interval: int,
            home: Path, run=subprocess.run) -> Path:
    # Resolving the executable symlink bypasses its virtual environment.
    repo, python, state_root = repo.resolve(), Path(os.path.abspath(python)), state_root.resolve()
    if not python.is_file():
        raise SystemExit(f"Python executable not found: {python}")
    with deployment_transaction(state_root):
        checkout = prepare_deploy_checkout(repo, state_root, run=run)
        logs = state_root / "logs"
        logs.mkdir(parents=True, exist_ok=True)
        path = plist_path(home)
        path.parent.mkdir(parents=True, exist_ok=True)
        prior_bytes, prior_env = _existing_plist(path)
        environment = {
            name: value for name, value in prior_env.items()
            if name not in POSTURE_ENV
        }
        environment.update(resolved_deploy_posture(os.environ))
        environment.update(managed_environment(os.environ))
        applied_posture = {
            name: environment[name] for name in POSTURE_ENV
            if name in environment
        }
        print("LaunchAgent posture: " + " ".join(
            f"{name}={applied_posture.get(name, '')}" for name in POSTURE_ENV))
        new_bytes = plistlib.dumps(
            launch_agent(
                checkout, python, state_root, interval, env=environment))
        domain = f"gui/{os.getuid()}"
        try:
            _replace_plist(path, new_bytes)
            bootout = run(
                ["launchctl", "bootout", domain, str(path)], check=False,
                text=True, capture_output=True)
            # No prior plist means "not loaded" is the expected first-install
            # result. A reinstall must successfully unload the prior job.
            if prior_bytes is not None and bootout.returncode != 0:
                raise subprocess.CalledProcessError(
                    bootout.returncode, bootout.args,
                    output=bootout.stdout, stderr=bootout.stderr)
            run(["launchctl", "bootstrap", domain, str(path)], check=True,
                text=True, capture_output=True)
        except (OSError, subprocess.CalledProcessError) as exc:
            recovery = _restore_launch_agent(
                path, prior_bytes, domain, run)
            raise SystemExit(
                f"LaunchAgent update failed; {recovery}: {exc}") from exc
    return path


def uninstall(*, home: Path, run=subprocess.run) -> Path:
    path = plist_path(home)
    domain = f"gui/{os.getuid()}"
    if path.exists():
        run(["launchctl", "bootout", domain, str(path)], check=False,
            text=True, capture_output=True)
        path.unlink()
    return path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    add = commands.add_parser("install")
    add.add_argument("--repo", type=Path, default=Path(__file__).resolve().parents[1])
    add.add_argument("--python", type=Path, default=Path(sys.executable))
    add.add_argument("--state-root", type=Path,
                     default=Path.home() / ".local/state/agent-os-v1")
    add.add_argument("--interval", type=int, default=60)
    commands.add_parser("uninstall")
    args = parser.parse_args(argv)
    home = Path.home()
    if args.command == "install":
        if args.interval < 10:
            parser.error("--interval must be at least 10 seconds")
        path = install(args.repo, args.python, args.state_root,
                       interval=args.interval, home=home)
        print(f"installed and loaded {path}")
    else:
        path = uninstall(home=home)
        print(f"unloaded and removed {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
