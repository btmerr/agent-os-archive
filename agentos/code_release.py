"""The operator's code-swap release on the hosted core.

Run it on the core as the service user, never as root::

    fly ssh console --app agentos-core --user agentos \\
        -C "python3 -m agentos.code_swap release <commit>"
    ... -C "python3 -m agentos.code_swap status"
    ... -C "python3 -m agentos.code_swap rollback"

``release <commit>``:

1. Fetch the commit into ``<state root>/core-release-source`` (cloned from
   ``AGENTOS_CORE_RELEASE_REPOSITORY`` when missing).
2. Refuse when a path changed since the image's commit is an image input
   (``image_inputs``): the image recipe, dependency declarations, or a
   module the supervisor process runs. Those need ``fly deploy``.
3. Build ``releases/<commit>`` with a private index, prove its tree hash is
   the commit's tree, add ``build-stamp.json`` and make it read-only. The
   newest ``RETAIN`` releases stay; the live and previous ones always do.
4. Prove this interpreter imports ``agentos`` from the release directory.
5. When the release expects schema versions the live code does not, first
   ask the supervisor whether it can switch now (``require_switchable``),
   then apply them with the release's own ``agentos.storage.deploy_state``
   (the step image releases run). The old code keeps running on the additive
   schema until it is replaced, but it cannot start again on it. A failed
   switch after that is held, not rolled back: the previous code cannot read
   the new schema.
6. Mark a core release pending (new GitHub deliveries wait for it), ask the
   supervisor to switch (agentos/code_swap.py) and wait for its verdict.
7. On success, record the commit in ``continuous-deploy.json`` and move the
   deploy checkout to it, as an image release did.

``rollback`` switches to the release before the live one (or the image's
own code), the same way. It refuses when the live release applied schema
versions, unless ``--force``. ``status`` prints what runs and why.

Exit codes: 0 healthy, 2 restored (the switch failed and the previous code
runs), 3 rollback failed, 4 refused before anything changed, 5 held.
"""

from __future__ import annotations

import argparse
import fnmatch
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid

from . import code_swap

#: Releases kept on the volume, the live and previous ones always among them.
RETAIN = 3
SWAP_TIMEOUT_SECONDS = 1800.0
PROBE_TIMEOUT_SECONDS = 60.0
STEP_TIMEOUT_SECONDS = 600.0
PENDING_NAME = "fly-core-pending-release.json"  # agentos.deploy.CORE_RELEASE_PENDING_NAME
PENDING_SCHEMA = "agentos.core-code-swap-pending.v1"
REPOSITORY_VAR = "AGENTOS_CORE_RELEASE_REPOSITORY"
EXIT_CODES = {"healthy": 0, "restored": 2, "rollback_failed": 3, "refused": 4, "held": 5}
#: Modules the supervisor process imports at start. That process keeps the
#: image's code, so a change to any of them needs a new image
#: (tests/test_code_swap.py checks the list against a fresh interpreter).
SUPERVISOR_MODULES = (
    "agentos/__init__.py", "agentos/code_swap.py", "agentos/core_memory_guard.py",
    "agentos/core_supervisor.py", "agentos/external_postgres.py", "agentos/log_signals.py",
    "agentos/paths.py")
IMAGE_INPUT_PREFIXES = ("containers/",)
IMAGE_INPUT_PATTERNS = (
    "fly*.toml", "pyproject.toml", "setup.py", "setup.cfg", "MANIFEST.in", ".dockerignore",
    "requirements*.txt", "constraints*.txt", "*.lock", "Dockerfile*", "*/Dockerfile*",
    "*.dockerfile", "*entrypoint*.sh")
_SMOKE = "import agentos, agentos.core_supervisor, agentos.server; print(agentos.__file__)"
_VERSIONS = ("import json; from agentos.storage.schema import expected_versions; "
             "print(json.dumps(sorted(version for version, _digest in expected_versions())))")
_SLUG = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")


class ReleaseError(Exception):
    """A refusal before the supervisor was asked to change anything."""


#: Other Machines' images and configs (the database Machine, workers, gates):
#: they never reach the core image, so they never block a core code swap.
CORE_IMAGE_DIR, CORE_FLY_CONFIG = "containers/core/", "fly.core.toml"


def _other_machine(path) -> bool:
    # A Dockerfile under tools/ builds another Machine's image (the gate's
    # tools/fly-gate/Dockerfile); the core reads it from a candidate checkout
    # as code. Matching it as a core image input refused the 2026-11-27 swap.
    return ((path.startswith(IMAGE_INPUT_PREFIXES) and not path.startswith(CORE_IMAGE_DIR))
            or (fnmatch.fnmatchcase(path, "fly*.toml") and path != CORE_FLY_CONFIG)
            or (path.startswith("tools/") and fnmatch.fnmatchcase(path.rpartition("/")[2], "Dockerfile*")))


def image_inputs(paths) -> list[str]:
    """The changed paths that only a new core image can deliver."""
    return sorted(path for path in paths if not _other_machine(path) and (
                  path in SUPERVISOR_MODULES or path.startswith(IMAGE_INPUT_PREFIXES)
                  or any(fnmatch.fnmatchcase(path, pattern) for pattern in IMAGE_INPUT_PATTERNS)))


def check_image_drift(git_dir, commit) -> list[str]:
    """Why the pinned check cell cannot verify for ``commit``; empty when it can.

    A code swap changes only the core's code, never the check cell's image,
    so the verifier files the cell runs (CHECK_CELL_MODULES) must be the same
    at ``commit`` as at the pin's source commit, and the pin must name one.
    On 2026-11-27 a swapped core expected a credential probe (fly_verify.py)
    that the untagged check image never wrote, and every Build's verification
    failed. The full import closure is left to the full release, which
    rebuilds the image: it spans nearly every module and would refuse every
    swap.
    """
    from .runner.worker_contract import CHECK_CELL_MODULES, image_commit
    image = os.environ.get("AGENTOS_FLY_CHECK_IMAGE", "").strip()
    if not image:
        return []
    pinned = image_commit(image)
    if pinned is None:
        return [f"check image {image.rsplit('@', 1)[0]} has no worker-<commit> tag, so its verifier "
                f"source cannot be compared with the candidate"]

    def git(*args):
        return subprocess.run(["git", f"--git-dir={git_dir}", *args], env=code_swap.git_env(), text=True,
                              capture_output=True, check=False, timeout=STEP_TIMEOUT_SECONDS)

    if git("cat-file", "-e", f"{pinned}^{{commit}}").returncode != 0:
        return [f"check image worker-{pinned}: source commit {pinned} is not in this repository"]

    def text(at, relative):
        done = git("show", f"{at}:{relative}")
        return done.stdout if done.returncode == 0 else None

    changed = [path for path in CHECK_CELL_MODULES if text(pinned, path) != text(commit, path)]
    return [f"check image worker-{pinned} predates changes to {', '.join(changed)}"] if changed else []


def _git(git_dir, *args, work_tree=None, index=None, check=True):
    env = code_swap.git_env()
    if index is not None:
        env["GIT_INDEX_FILE"] = str(index)
    argv = ["git", f"--git-dir={git_dir}", *([f"--work-tree={work_tree}"] if work_tree else []), *args]
    done = subprocess.run(argv, env=env, text=True, capture_output=True, check=False,
                          cwd=work_tree or git_dir, timeout=STEP_TIMEOUT_SECONDS)
    if check and done.returncode != 0:
        raise ReleaseError(f"git {args[0]} failed: {done.stderr.strip()[-300:]}")
    return done.stdout.strip()


def tree_hash(git_dir, directory) -> str:
    """The git tree of every file under ``directory`` except its build stamp."""
    with tempfile.TemporaryDirectory(prefix=".index-", dir=Path(directory).parent) as scratch:
        index = Path(scratch) / "index"
        _git(git_dir, "add", "--all", "--force", "--", ".", f":(exclude){code_swap.STAMP}",
             work_tree=directory, index=index)
        return _git(git_dir, "write-tree", work_tree=directory, index=index)


def _set_writable(root, writable):
    for directory, _subdirectories, files in os.walk(root):
        for name in files:
            path = os.path.join(directory, name)
            if not os.path.islink(path):
                mode = os.stat(path).st_mode & 0o777
                os.chmod(path, mode | 0o200 if writable else mode & ~0o222)
        mode = os.stat(directory).st_mode & 0o777
        os.chmod(directory, mode | 0o700 if writable else mode & ~0o222)


def remove_release(path) -> None:
    path = Path(path)
    if path.is_dir() and not path.is_symlink():
        _set_writable(path, True)
        shutil.rmtree(path, ignore_errors=True)


def materialize(git_dir, state_root, commit, tree) -> dict:
    """``releases/<commit>``: the exact tree of ``commit``, its stamp, read-only."""
    releases = code_swap.releases_dir(state_root)
    releases.mkdir(mode=0o700, exist_ok=True)
    target = releases / commit
    if code_swap.valid_release(state_root, str(target), commit, tree) and tree_hash(git_dir, target) == tree:
        return {"commit": commit, "tree": tree, "path": str(target)}
    remove_release(target)
    for leftover in releases.glob(".stage-*"):
        remove_release(leftover)
    if _git(git_dir, "rev-parse", f"{commit}^{{tree}}") != tree:
        raise ReleaseError(f"{tree} is not the tree of {commit}")
    stage = releases / f".stage-{commit[:12]}-{uuid.uuid4().hex[:8]}"
    stage.mkdir(mode=0o700)
    try:
        with tempfile.TemporaryDirectory(prefix=".index-", dir=releases) as scratch:
            index = Path(scratch) / "index"
            _git(git_dir, "read-tree", commit, work_tree=stage, index=index)
            _git(git_dir, "checkout-index", "--all", "--force", work_tree=stage, index=index)
        if (stage / code_swap.STAMP).exists():
            raise ReleaseError(f"the commit tracks {code_swap.STAMP}")
        observed = tree_hash(git_dir, stage)
        if observed != tree:
            raise ReleaseError(f"the release directory's tree {observed} is not {tree}")
        code_swap.write_json(stage / code_swap.STAMP, {"commit": commit, "tree": tree})
        _set_writable(stage, False)
        os.rename(stage, target)
    except BaseException:
        remove_release(stage)
        raise
    return {"commit": commit, "tree": tree, "path": str(target)}


def prune(state_root, keep, retain=RETAIN) -> list[str]:
    """Remove all but the newest ``retain`` releases; never one in ``keep``."""
    def built(entry):
        stamp = entry / code_swap.STAMP
        return stamp.stat().st_mtime if stamp.exists() else 0.0
    releases = code_swap.releases_dir(state_root)
    entries = sorted((entry for entry in releases.iterdir()
                      if entry.is_dir() and code_swap._COMMIT.fullmatch(entry.name)), key=built, reverse=True)
    kept = {str(Path(path)) for path in keep if path}
    removed = []
    for entry in entries:
        if str(entry) in kept:
            continue
        if len(kept) < retain:
            kept.add(str(entry))
            continue
        remove_release(entry)
        removed.append(entry.name)
    return removed


# -- release steps ----------------------------------------------------------

def source_repository(state_root) -> str:
    """The release source's git directory; cloned once when missing."""
    source = Path(state_root) / code_swap.SOURCE
    if not (source / ".git").exists():
        slug = os.environ.get(REPOSITORY_VAR, "").strip()
        if not _SLUG.fullmatch(slug) or ".." in slug:
            raise ReleaseError(f"{source} is missing and {REPOSITORY_VAR} names no repository to clone")
        done = subprocess.run(["git", "clone", "--quiet", f"https://github.com/{slug}.git", str(source)],
                              env=code_swap.git_env(), text=True, capture_output=True,
                              timeout=STEP_TIMEOUT_SECONDS)
        if done.returncode != 0:
            raise ReleaseError(f"git clone failed: {done.stderr.strip()[-300:]}")
    return str(source / ".git")


def resolve(git_dir, commit) -> tuple[str, str]:
    """Fetch origin, then the full commit and its tree."""
    def lookup():
        return _git(git_dir, "rev-parse", "--verify", "--quiet", f"{commit}^{{commit}}", check=False)
    _git(git_dir, "fetch", "--quiet", "origin", check=False)
    full = lookup()
    if not code_swap._COMMIT.fullmatch(full):
        _git(git_dir, "fetch", "--quiet", "origin", commit, check=False)
        full = lookup()
    if not code_swap._COMMIT.fullmatch(full):
        raise ReleaseError(f"commit {commit} is not in the release source after fetching origin")
    return full, _git(git_dir, "rev-parse", f"{full}^{{tree}}")


def _python(python, code_dir, program, timeout=STEP_TIMEOUT_SECONDS, extra=None):
    """Run ``program`` with ``agentos`` imported from ``code_dir`` only."""
    env = {**os.environ, "PYTHONPATH": str(code_dir), "PYTHONDONTWRITEBYTECODE": "1", **(extra or {})}
    return subprocess.run([str(python), "-B", "-P", *program], cwd=str(code_dir), env=env, text=True,
                          capture_output=True, check=False, timeout=timeout)


def smoke(python, release) -> None:
    done = _python(python, release["path"], ["-c", _SMOKE])
    loaded = (done.stdout or "").strip().splitlines()[-1:] or [""]
    if done.returncode != 0 or loaded[0] != str(Path(release["path"]) / "agentos" / "__init__.py"):
        raise ReleaseError("import smoke failed: " + " ".join(((done.stderr or "") + loaded[0]).split())[-400:])


def schema_versions(python, code_dir) -> list[int]:
    done = _python(python, code_dir, ["-c", _VERSIONS])
    try:
        return [int(version) for version in json.loads(done.stdout.strip().splitlines()[-1])]
    except (ValueError, IndexError, TypeError):
        raise ReleaseError(f"schema versions of {code_dir} are unreadable: "
                           + " ".join((done.stderr or "").split())[-300:]) from None


def migrate(python, state_root, release) -> None:
    """The release's own schema step against the live database."""
    config = Path(state_root) / "postgres.json"
    done = _python(python, release["path"], ["-m", "agentos.storage.deploy_state", "--state-root",
                                              str(state_root)], extra={"AGENTOS_POSTGRES_CONFIG": str(config)})
    try:
        report = json.loads(done.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        report = {}
    if done.returncode != 0 or "versions" not in report:
        raise ReleaseError(f"schema migration failed: exit {done.returncode}, "
                           f"error {report.get('error')}, sqlstate {report.get('sqlstate')}")


def live_code(state_root):
    """The directory the application children import from now."""
    selected = code_swap.selected_release(state_root)
    return Path(selected["path"]) if selected else code_swap.image_stamp_path().parent


def request_swap(state_root, message, *, timeout=SWAP_TIMEOUT_SECONDS, sleep=time.sleep,
                 clock=time.monotonic) -> dict:
    """Hand ``message`` to the supervisor and wait for its answer."""
    control = Path(state_root) / "core"
    capability = code_swap.read_json(control / code_swap.CAPABILITY) or {}
    try:
        os.kill(int(capability.get("pid")), 0)
    except PermissionError:
        pass
    except (TypeError, ValueError, ProcessLookupError):
        raise ReleaseError("no running supervisor performs code swaps (core/supervisor.json); "
                           "this image predates them: release it with fly deploy") from None
    if capability.get("code_swap") is not True:
        raise ReleaseError("the running supervisor does not perform code swaps")
    message = {"id": uuid.uuid4().hex, "action": "swap", "pid": os.getpid(), **message}
    code_swap.write_json(control / "request.json", message)
    deadline = clock() + timeout
    while clock() < deadline:
        response = code_swap.read_json(control / "response.json") or {}
        if response.get("id") == message["id"]:
            if response.get("error"):
                raise ReleaseError(response["error"])
            return response.get("verdict") or {}
        sleep(0.5)
    raise ReleaseError(f"the supervisor answered nothing within {timeout:g} s; "
                       "read releases/swap-verdict.json with status")


def require_switchable(state_root) -> None:
    """Refuse a schema step that the supervisor could not follow with a switch.

    The supervisor refuses a switch while a child is starting or restarting.
    A release applied schema version 42 while the worker restarted in a loop;
    the switch was refused, the code that stayed could not open the new
    schema, and the core was down until an image release (2026-11-29).
    A supervisor that does not advertise the probe is not asked.
    """
    capability = code_swap.read_json(Path(state_root) / "core" / code_swap.CAPABILITY) or {}
    if capability.get("probe") is True:
        request_swap(state_root, {"action": "probe"}, timeout=PROBE_TIMEOUT_SECONDS)


def record_deployed(state_root, commit, tree, path) -> dict:
    """Where the rest of the core reads the deployed commit; best effort."""
    recorded, root = {}, Path(state_root)
    attestation = root / "continuous-deploy.json"
    data = code_swap.read_json(attestation)
    if data is not None:
        data["deployed_commit"] = commit
        if isinstance(data.get("fly_core"), dict):
            data["fly_core"].update(deployed_commit=commit, proved_at=time.time())
            data["fly_core"].pop("code_swap", None)
            if path:
                data["fly_core"]["code_swap"] = {"commit": commit, "tree": tree, "path": path,
                                                 "switched_at": time.time()}
        temporary = attestation.with_name(f".{attestation.name}.tmp")
        temporary.unlink(missing_ok=True)
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w") as stream:
            stream.write(json.dumps(data, indent=2, sort_keys=True) + "\n")
        os.replace(temporary, attestation)
        recorded["attestation"] = str(attestation)
    checkout = root / "deploy-checkout"
    if (checkout / ".git").exists():
        done = subprocess.run(["git", "-C", str(checkout), "reset", "--quiet", "--hard", commit],
                              env=code_swap.git_env(), text=True, capture_output=True,
                              timeout=STEP_TIMEOUT_SECONDS)
        recorded["deploy_checkout"] = "moved" if done.returncode == 0 else done.stderr.strip()[-200:]
    return recorded


def _swap(state_root, message, *, label):
    """Publish the pending marker around one supervisor switch."""
    marker = Path(state_root) / PENDING_NAME
    code_swap.write_json(marker, {"schema": PENDING_SCHEMA, "activation": "code_swap",
                                  "candidate": message.get("commit") or label, "issued_at": time.time()})
    try:
        return request_swap(state_root, message)
    finally:
        marker.unlink(missing_ok=True)


def release(state_root, commit, *, python=sys.executable) -> dict:
    git_dir = source_repository(state_root)
    commit, tree = resolve(git_dir, commit)
    image = code_swap.read_stamp(code_swap.image_stamp_path())
    if not image:
        raise ReleaseError("the image's build stamp is unreadable")
    changed = _git(git_dir, "diff", "--name-only", "--no-renames", image["commit"], commit).splitlines()
    inputs = image_inputs(changed)
    if inputs:
        raise ReleaseError("needs an image release (fly deploy): " + ", ".join(inputs[:10]))
    stale = check_image_drift(git_dir, commit)
    if stale:
        raise ReleaseError("needs a release that rebuilds the check-cell image: " + "; ".join(stale)[:400])
    live = code_swap.read_json(code_swap.releases_dir(state_root) / code_swap.LIVE) or {}
    built = materialize(git_dir, state_root, commit, tree)
    pruned = prune(state_root, keep=(built["path"], live.get("path"), (live.get("previous") or {}).get("path")))
    smoke(python, built)
    running = set(schema_versions(python, live_code(state_root)))
    applied = sorted(set(schema_versions(python, built["path"])) - running)
    if applied:
        require_switchable(state_root)
        migrate(python, state_root, built)
    verdict = _swap(state_root, {**built, "applied_schema_versions": applied}, label=commit)
    result = {"command": "release", "commit": commit, "tree": tree, "path": built["path"],
              "changed_paths": len(changed), "applied_schema_versions": applied, "pruned": pruned,
              "verdict": verdict}
    if verdict.get("outcome") == "healthy":
        result["recorded"] = record_deployed(state_root, commit, tree, built["path"])
    return result


def rollback(state_root, *, force=False) -> dict:
    live = code_swap.read_json(code_swap.releases_dir(state_root) / code_swap.LIVE)
    if not live or code_swap.selected_release(state_root) is None:
        raise ReleaseError("nothing to roll back: the core runs its image's code")
    if live.get("applied_schema_versions") and not force:
        raise ReleaseError(f"the live release applied schema versions {live['applied_schema_versions']}; "
                           "the previous code may not read them (--force to roll back anyway)")
    previous = live.get("previous")
    message = dict(previous) if previous else {"image": True}
    verdict = _swap(state_root, message, label="image")
    result = {"command": "rollback", "from": live.get("commit"), "verdict": verdict}
    if verdict.get("outcome") == "healthy":
        target = previous or code_swap.read_stamp(code_swap.image_stamp_path())
        result["recorded"] = record_deployed(state_root, target.get("commit"), target.get("tree"),
                                             (previous or {}).get("path"))
    return result


def status(state_root) -> dict:
    releases = code_swap.releases_dir(state_root)
    selected = code_swap.selected_release(state_root)
    return {
        "image": code_swap.read_stamp(code_swap.image_stamp_path()),
        "runs": selected or "image", "live_record": code_swap.read_json(releases / code_swap.LIVE),
        "last_verdict": code_swap.read_json(releases / code_swap.VERDICT),
        "supervisor": code_swap.read_json(Path(state_root) / "core" / code_swap.CAPABILITY),
        "release_pending": (Path(state_root) / PENDING_NAME).exists(),
        "releases": sorted(entry.name for entry in releases.iterdir()
                           if code_swap._COMMIT.fullmatch(entry.name)) if releases.is_dir() else []}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="python3 -m agentos.code_swap", description=__doc__.split("\n")[0])
    parser.add_argument("--state-root", default=os.environ.get("AGENTOS_STATE_ROOT") or "/data/agentos")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("release").add_argument("commit")
    commands.add_parser("rollback").add_argument("--force", action="store_true")
    commands.add_parser("status")
    args = parser.parse_args(argv)
    if os.geteuid() == 0:
        print(json.dumps({"outcome": "refused", "detail": "run as the agentos user (--user agentos)"}))
        return EXIT_CODES["refused"]
    state_root = Path(args.state_root)
    try:
        if args.command == "status":
            result = status(state_root)
        elif args.command == "release":
            result = release(state_root, args.commit)
        else:
            result = rollback(state_root, force=args.force)
    except ReleaseError as exc:
        print(json.dumps({"command": args.command, "outcome": "refused", "detail": str(exc)}))
        return EXIT_CODES["refused"]
    print(json.dumps(result, indent=2, sort_keys=True))
    return EXIT_CODES.get((result.get("verdict") or {}).get("outcome"), 1) if "verdict" in result else 0
