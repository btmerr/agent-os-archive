"""OS-enforced ``write-contained`` support for engines without a sandbox.

The claude and grok executors run with `--permission-mode acceptEdits/auto`,
so tool policy is the only thing standing between the agent and the rest of the
filesystem. That is a soft boundary the model can be talked around. This module
adds a kernel-enforced write boundary: a macOS `sandbox-exec` (Seatbelt / SBPL)
profile. It is not ``read-contained``: reads stay open so engines load config,
reaches the keychain via /usr/bin/security, and forks Bash freely — while
confining every file WRITE to the run's worktree, its run directory, and the
standard temp roots. Everything else (writes under $HOME, the base repo, /usr)
is denied at the kernel level. By default it is not ``egress-contained``;
engine API and other network traffic remain allowed. Under the executor
egress cell (``egress_contained=True``, see ``runner/egress.py``) every socket
except loopback is denied and the engine reaches its API only through the
run's allow-list proxy on 127.0.0.1. Terms: ``docs/CLAIM_LEXICON.md``.

Codex has its own Seatbelt profile (`codex_isolation_argv`) and is wrapped
here only under the egress cell; Hermes runs with a full inherited env by
design and is never wrapped.
"""

from __future__ import annotations

import sys
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path

from .egress import LOG_NAME as _EGRESS_LOG, MANIFEST_NAME as _EGRESS_MANIFEST

SANDBOX_EXEC = "/usr/bin/sandbox-exec"


def python_environment(executable: Path) -> Path | None:
    """Identify a POSIX venv without running its configuration or packages."""
    entry = executable.absolute()
    prefix = entry.parent.parent.resolve()
    if (entry.name.startswith('python') and entry.parent.name == 'bin'
            and (prefix / 'pyvenv.cfg').is_file()):
        if Path.home().resolve().is_relative_to(prefix):
            raise OSError('verification.python_environment_root_too_broad')
        return prefix
    return None


def python_launch_path(requested: Path, resolved: Path, worktree: Path) -> str:
    """Keep a host venv's invocation path; identity still binds its binary."""
    prefix = python_environment(requested)
    if prefix is None:
        return resolved.as_posix()
    lexical = Path(os.path.abspath(requested))
    if lexical.is_relative_to(worktree.resolve()) or prefix.is_relative_to(worktree.resolve()):
        raise OSError('verification.candidate_python_environment_untrusted')
    return (requested.parent.resolve(strict=True) / requested.name).as_posix()


#: The interpreter probe's process seam; disposable checks replace it.
_run_probe = subprocess.run


def python_dependencies(executable, *, system_roots, tool_roots, probe_env):
    """Probe only the trusted base binary, never a venv's startup hooks."""
    path = Path(executable).resolve()
    trusted = any(path == root or path.is_relative_to(root) for root in system_roots)
    if not trusted:
        trusted = any(entry.is_file() and entry.resolve() == path
                      for root in tool_roots for entry in root.iterdir())
    if not trusted or not path.name.startswith('python'):
        return None, ()
    probe = _run_probe([str(path), '-I', '-S', '-c',
        'import site,sys;print(sys.base_prefix);print(site.getuserbase());print(site.getusersitepackages())'],
        env=probe_env, capture_output=True, text=True, check=False)
    lines = probe.stdout.splitlines()
    if probe.returncode or len(lines) != 3:
        return None, ()
    prefix, base, packages = map(Path, lines)
    if not prefix.is_dir() or not path.is_relative_to(prefix.resolve()) or not base.is_absolute():
        return None, ()
    roots = [prefix.resolve()]
    environment = python_environment(Path(executable))
    if packages.is_dir() and packages.resolve().is_relative_to(Path.home().resolve()):
        roots.append(packages.resolve())
    if environment is not None:
        roots.append(environment)
    return base.as_posix(), tuple(dict.fromkeys(roots))


@dataclass(frozen=True)
class HostWriteSandboxCapability:
    """Write-containment capability supplied by the current host platform."""

    name: str
    os_enforced: bool
    required_launch_behavior: str
    reason: str = ""


def host_write_sandbox_capability() -> HostWriteSandboxCapability:
    """Declare the host wrapper available to sandbox-required adapters.

    macOS uses Seatbelt. Linux uses bubblewrap, claimed only after a real
    write self-test passes (``runner/linux_sandbox.py``); otherwise the
    reason says why. The service checks the wrapper before launch, so
    required launches without a wrapper stay fail-closed rather than
    falling back to uncontained execution.
    """
    if sys.platform == "darwin":
        return HostWriteSandboxCapability("Seatbelt", True, "fail-closed")
    if sys.platform.startswith("linux"):
        from . import linux_sandbox
        contained, reason = linux_sandbox.probe()
        if contained:
            return HostWriteSandboxCapability("bubblewrap", True, "fail-closed")
        return HostWriteSandboxCapability("unavailable", False, "fail-closed", reason)
    return HostWriteSandboxCapability("unavailable", False, "fail-closed")

def high_assurance_launch_refusal(argv) -> str | None:
    """Why a prepared launch does not qualify for High Assurance, or ``None``.

    High Assurance admission (``execution_admission.py``) inspects only the
    Seatbelt launch. A bubblewrap launch is write-contained, but admission
    does not inspect it yet, so it is refused by name rather than passed.
    """
    if argv and argv[0] == SANDBOX_EXEC:
        return None
    if host_write_sandbox_capability().name == "bubblewrap":
        return "High Assurance admission inspects only Seatbelt; this host uses bubblewrap"
    return "the prepared launch has no Seatbelt wrapper"


# macOS symlinks these to their /private/... realpaths; the profile must list
# the resolved targets or `(subpath ...)` never matches an actual write.
_TEMP_ROOTS = ("/private/tmp", "/private/var/folders")


def _sbpl_string(value: str) -> str:
    """Quote a path as an SBPL string literal (backslash + quote escaped)."""
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _resolved_subpaths(*paths: Path | str) -> list[str]:
    """Realpath every path and dedupe, preserving first-seen order."""
    seen: dict[str, None] = {}
    for path in paths:
        resolved = Path(path).resolve().as_posix()
        seen.setdefault(resolved, None)
    return list(seen)


def build_profile(
    *,
    worktree: Path,
    run_dir: Path,
    network: bool,
    tmpdir: Path | str | None = None,
    extra_writable: tuple[Path | str, ...] = (),
    egress_contained: bool = False,
) -> str:
    """Return a ``write-contained`` SBPL profile: deny writes, then re-allow
    writes under the resolved worktree, run directory, temp roots (and any
    extras). By default network is allowed — the engine needs its API; the
    web-tool selection is enforced at the CLI level, never here.

    With ``egress_contained`` the profile also denies every socket except
    loopback (TCP on localhost, and unix sockets under the writable roots):
    the engine's API traffic then goes through the run's allow-list proxy,
    which the supervisor runs on 127.0.0.1 (``runner/egress.py``). Seatbelt
    cannot name a remote host or address, so this is the whole of what the
    kernel can enforce; the proxy supplies the destination scoping.

    The profile is ``uncontained`` for reads; only writes outside the
    allow-list (and, under the cell, non-loopback sockets) fail at the OS
    level. A linked worktree's shared ``.git`` (``linux_sandbox.shared_git_dir``)
    is denied after the allow block, so a temp or extra root never reopens
    it; an unreadable or malformed ``.git`` file raises instead."""
    temp_roots: list[Path | str] = [*_TEMP_ROOTS]
    if tmpdir is not None:
        temp_roots.append(tmpdir)
    writable = _resolved_subpaths(
        worktree, run_dir, *temp_roots, *extra_writable,
    )
    lines = [
        "(version 1)",
        ";; allow-default base: reads, exec/fork, keychain, config all stay open",
        "(allow default)",
        ";; hard write containment: deny every write, then re-allow the roots",
        "(deny file-write*)",
        ";; subprocesses use the null device for ordinary stdio plumbing",
        '(allow file-write* (literal "/dev/null"))',
        "(allow file-write*",
        *[f"    (subpath {_sbpl_string(path)})" for path in writable],
        ")",
    ]
    from .linux_sandbox import shared_git_dir
    shared = shared_git_dir(worktree)
    if shared is not None:
        lines.extend([
            ";; a linked worktree's shared .git (config, hooks, refs) stays",
            ";; read-only even when a writable root above covers it",
            f"(deny file-write* (subpath {_sbpl_string(shared)}))",
        ])
    if egress_contained:
        # Learned from mission 01KXSKB7GB: a flat network deny produced
        # ENOTFOUND and a dead run, because the engine's own API connection
        # is its lifeline. The cell keeps that lifeline open through the
        # loopback proxy instead of the open internet: loopback stays
        # allowed in every direction, unix sockets under the writable roots
        # stay allowed, and everything else (including DNS, which the proxy
        # performs on the engine's behalf) is denied at the kernel.
        lines.extend([
            ";; egress containment: only loopback; the run's allow-list proxy",
            ";; on 127.0.0.1 is the engine's sole route to its API",
            "(deny network*)",
            '(allow network-bind (local ip "localhost:*"))',
            '(allow network-inbound (local ip "localhost:*"))',
            '(allow network-outbound (remote ip "localhost:*"))',
            *[f"(allow network-bind (local unix-socket (subpath {_sbpl_string(path)})))"
              for path in writable],
            *[f"(allow network-outbound (remote unix-socket (subpath {_sbpl_string(path)})))"
              for path in writable],
            ";; the cell's evidence stays the supervisor's: the executor cannot",
            ";; append to, replace, or remove the manifest or the log",
            *[f"(deny file-write* (literal {_sbpl_string(path)}))"
              for path in _resolved_subpaths(
                  Path(run_dir) / _EGRESS_MANIFEST, Path(run_dir) / _EGRESS_LOG)],
        ])
    # The mission's web-tool setting governs the agent's WEB TOOLS at the
    # CLI level (--disallowedTools / web_search config), not the OS level.
    # The ``network`` parameter is retained for signature stability.
    _ = network
    return "\n".join(lines) + "\n"


def wrap_argv(argv: list[str], *, profile_path: Path | str) -> list[str]:
    """Prefix an engine argv with the sandbox-exec invocation for a profile."""
    return [SANDBOX_EXEC, "-f", Path(profile_path).as_posix(), *argv]


#: The PATH every write-contained engine starts with; the launcher's own
#: PATH never reaches the engine (RR-024).
LAUNCH_PATH = "/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin"
#: Variables with these prefixes point git, Python or the dynamic loader at
#: code the engine did not choose; the cleaner drops every one of them.
POISONED_PREFIXES = ("GIT_", "PYTHON", "LD_", "DYLD_")
#: Git config every launched process carries, so even git called by absolute
#: path runs no fsmonitor command and no hook from a repository's config.
GIT_LAUNCH_CONFIG = (("core.fsmonitor", "false"), ("core.hooksPath", "/dev/null"))


def git_config_environment() -> dict[str, str]:
    """``GIT_LAUNCH_CONFIG`` as GIT_CONFIG_COUNT/KEY_n/VALUE_n variables."""
    environment = {"GIT_CONFIG_COUNT": str(len(GIT_LAUNCH_CONFIG))}
    for index, (key, value) in enumerate(GIT_LAUNCH_CONFIG):
        environment[f"GIT_CONFIG_KEY_{index}"] = key
        environment[f"GIT_CONFIG_VALUE_{index}"] = value
    return environment


# The git guard's body; ``git_guard_program`` prefixes the interpreter and
# the fixed values. Leading global options stay in front of the subcommand,
# and the listing runs with them so it reads the config git itself will.
_GIT_GUARD = r'''
import os, subprocess, sys

# Leading options whose value is the next argument.
VALUED = ("-C", "-c", "--git-dir", "--work-tree", "--namespace",
          "--config-env", "--attr-source", "--super-prefix")
# Leading options that git runs as the command itself.
FINAL = ("-v", "--version", "-h", "--help", "--exec-path", "--html-path",
         "--man-path", "--info-path")


def refuse(reason):
    sys.stderr.write("agentos git guard: " + reason + "\n")
    raise SystemExit(128)


def real_git():
    here = os.path.dirname(os.path.realpath(__file__))
    for entry in LAUNCH_PATH.split(":"):
        if not entry or os.path.realpath(entry) == here:
            continue
        candidate = os.path.join(entry, "git")
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    refuse("no git on " + LAUNCH_PATH)


def split(arguments):
    index = 0
    while index < len(arguments):
        argument = arguments[index]
        if (not argument.startswith("-") or argument in FINAL
                or argument.startswith("--list-cmds")):
            break
        index += 2 if argument in VALUED else 1
    return arguments[:index], arguments[index:]


git = real_git()
leading, rest = split(sys.argv[1:])
listing = subprocess.run(
    [git, *leading, "config", "--list", "--includes", "--name-only", "-z"],
    stdin=subprocess.DEVNULL, capture_output=True, check=False)
if listing.returncode:
    detail = os.fsdecode(listing.stderr).strip() or "exit status %d" % listing.returncode
    refuse("cannot list the repository config, so the command did not run: " + detail)
drivers = dict.fromkeys(
    key[len("filter."):key.rindex(".")]
    for key in os.fsdecode(listing.stdout).split("\0")
    if key.lower().startswith("filter.") and key.count(".") >= 2)
overrides = []
for name in drivers:
    if "=" in name:
        refuse("filter driver %r cannot be switched off, so the command did not run" % name)
    for setting in ("clean=", "smudge=", "process=", "required=false"):
        overrides += ["-c", "filter." + name + "." + setting]
for setting in FIXED:
    overrides += ["-c", setting]
os.execv(git, [git, *leading, *overrides, *rest])
'''


def git_guard_program() -> str:
    """The git guard, run by this interpreter, isolated and without bytecode.

    It finds the real git on ``LAUNCH_PATH`` (skipping its own directory),
    lists the config git would read with the caller's leading options, and
    execs git with ``-c`` overrides that empty every listed filter driver's
    clean, smudge and process commands, make it optional, and turn off
    fsmonitor and hooks. A failed listing prints the reason and exits 128
    without running the command.
    """
    fixed = [f"{key}={value}" for key, value in GIT_LAUNCH_CONFIG]
    return (f"#!{sys.executable} -IB\n"
            '"""Agent OS git guard: repository config runs no command (RR-021)."""\n'
            f"LAUNCH_PATH = {LAUNCH_PATH!r}\n"
            f"FIXED = {fixed!r}\n" + _GIT_GUARD)


def write_git_guard(directory: Path) -> Path:
    """Write the guard as ``directory/git``; put ``directory`` first on PATH."""
    if directory.is_symlink():
        raise OSError(f"git guard directory is a symlink: {directory}")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    guard = directory / "git"
    guard.unlink(missing_ok=True)
    guard.write_text(git_guard_program(), encoding="utf-8")
    guard.chmod(0o700)
    return directory


def cleaner_argv() -> list[str]:
    """The trusted prefix that cleans the environment, then execs the engine.

    It goes directly inside the write wrapper, ahead of the engine argv. The
    interpreter starts isolated (``-I`` ignores PYTHON* variables, the user
    site and the working directory) and writes no bytecode (``-B``). The
    program imports only ``os`` and ``sys``: it drops every variable with a
    poisoned prefix, writes the git guard into a fresh directory under
    TMPDIR, sets PATH to that directory followed by ``LAUNCH_PATH``, adds
    ``git_config_environment()`` and replaces itself with the engine. Every
    other variable reaches the engine unchanged.
    """
    program = (
        "import os,sys\n"
        "env={k:v for k,v in os.environ.items()"
        f" if not k.startswith({POISONED_PREFIXES!r})}}\n"
        "guard=os.path.join(env.get('TMPDIR') or '/tmp',"
        "'agentos-git-guard-'+os.urandom(8).hex())\n"
        "os.mkdir(guard,0o700)\n"
        "with open(os.path.join(guard,'git'),'x',encoding='utf-8') as f:"
        f"f.write({git_guard_program()!r})\n"
        "os.chmod(os.path.join(guard,'git'),0o700)\n"
        f"env['PATH']=guard+':'+{LAUNCH_PATH!r}\n"
        f"env.update({git_config_environment()!r})\n"
        "os.execvpe(sys.argv[1],sys.argv[1:],env)\n"
    )
    return [sys.executable, "-I", "-B", "-c", program]


# Disposable dependency/build state with protected verification sources.
import hashlib
import json
import shutil
import stat
from types import SimpleNamespace
from . import executor as dependencies

def _uv_dependency_context(
    cwd: Path, scratch: Path, *, network: bool, seed_cache: bool,
) -> tuple[dict[str, str], tuple[Path, ...]]:
    """Route uv's mutable project state to scratch and bind a prewarmed store.

    A verification command must never create an ignored ``.venv`` in the
    immutable candidate. Repositories with ``uv.lock`` therefore get a scratch
    project environment and cache. Operators may prewarm the durable store
    below the Agent OS state root; its cache is copied into per-command
    scratch while both source trees remain content-bound dependencies.
    """
    if not (cwd / "uv.lock").is_file():
        return {}, ()

    cache = scratch / "uv-cache"
    if seed_cache:
        cache.mkdir(exist_ok=True)
    environment = {
        "UV_CACHE_DIR": cache.as_posix(),
        "UV_PROJECT_ENVIRONMENT": (scratch / "uv-project").as_posix(),
    }
    if not network:
        environment.update({
            "UV_OFFLINE": "1",
            "UV_PYTHON_DOWNLOADS": "never",
        })

    state_value = os.environ.get("AGENTOS_STATE_ROOT")
    if not state_value:
        return environment, ()
    state_root = Path(state_value).expanduser().resolve()
    store = state_root / "verification-dependencies" / "uv"
    source_cache = store / "cache"
    python_install = store / "python"
    roots: list[Path] = []
    if source_cache.is_dir():
        resolved_cache = source_cache.resolve(strict=True)
        if not resolved_cache.is_relative_to(state_root):
            raise OSError("uv verification cache escapes the Agent OS state root")
        if seed_cache:
            shutil.copytree(
                resolved_cache, cache, dirs_exist_ok=True, symlinks=True,
            )
        roots.append(resolved_cache)
    if python_install.is_dir():
        resolved_python = python_install.resolve(strict=True)
        if not resolved_python.is_relative_to(state_root):
            raise OSError("uv Python store escapes the Agent OS state root")
        environment["UV_PYTHON_INSTALL_DIR"] = resolved_python.as_posix()
        roots.append(resolved_python)
    return environment, tuple(roots)




def prepare(argv, worktree, scratch, run_root, *, network, tool_path, contained=False, destinations=None,
            run_user=None, timeout_seconds=600):
    projects = dependencies.requested_projects([argv])
    if not projects or not dependencies.plan(worktree, projects):
        return None
    copy = scratch / 'project'
    shutil.copytree(worktree, copy, symlinks=True,
                    ignore=shutil.ignore_patterns('.git', '.venv', '.pnpm-store'))
    git_dir = dependencies.git(worktree, 'rev-parse', '--absolute-git-dir').decode().strip()
    (copy / '.git').write_text('gitdir: ' + git_dir + '\n')
    # Reject escaped source/dependency aliases before executing package code.
    for parent, dirs, files in os.walk(copy, followlinks=False):
        for name in dirs + files:
            path = Path(parent) / name
            if path.is_symlink():
                original = Path(worktree) / path.relative_to(copy)
                target = original.resolve()
                if not target.is_relative_to(Path(worktree).resolve()):
                    raise ValueError('dependency.verification_alias_outside_candidate')
                path.unlink()
                path.symlink_to(os.path.relpath(copy / target.relative_to(Path(worktree).resolve()), path.parent))
    env = dependencies.environment(scratch / 'state-root/dependencies')
    # Caches stay run-owned; verification receives a private copy, never a
    # writable grant to an executor's old cache or the user's home cache.
    prior = Path(run_root) / 'state-root/dependencies'
    for name in ('pnpm-store', 'npm-cache', 'yarn-cache', 'uv-cache', 'cache', 'data', 'config'):
        source, destination = prior / name, scratch / 'state-root/dependencies' / name
        if source.is_dir() and not source.is_symlink():
            shutil.copytree(source, destination, dirs_exist_ok=True, symlinks=True)
    from . import verify
    context = SimpleNamespace(worktree=copy, run_dir=scratch,
        dependency_projects=projects, network=network, inherited_write_containment=contained,
        preparation_profile=verify._seatbelt_profile(['/'], [], [str(copy), str(scratch)],
            verify._git_immutable_roots(copy), network, destinations=destinations))
    control = scratch.parent / ('dependency-control-' + scratch.name) if run_user else None
    dependencies.prepare(context, {'PATH': tool_path, **env}, run_user=run_user,
                         control_root=control, timeout_seconds=timeout_seconds)
    return observe(argv, worktree, scratch, run_user=run_user)


def observe(argv, worktree, scratch, *, run_user=None):
    copy = scratch / 'project'
    if not copy.exists():
        return None
    if copy.is_symlink() or not copy.resolve().is_relative_to(scratch.resolve()):
        raise OSError('dependency.verification_copy_escaped')
    projects = dependencies.requested_projects([argv])
    tracked = set(filter(None, dependencies.git(worktree, 'ls-files', '-z').decode().split('\0')))
    if source_digest(copy, tracked) != source_digest(worktree, tracked):
        raise OSError('dependency.verification_source_changed')
    from .verify import IGNORED_BUILD_OUTPUT_SWEEP_DIRS
    outputs = []
    for _manager, directory in projects:
        # Build outputs share the candidate sweep's list, so a preview build
        # (dist-preview, .next, ...) may write in this disposable copy.
        for name in ('node_modules', '.cache', '.venv', '.pytest_cache', '.ruff_cache',
                     '.mypy_cache', '.hypothesis', 'tsconfig.tsbuildinfo',
                     *IGNORED_BUILD_OUTPUT_SWEEP_DIRS):
            relative = str(Path(directory) / name)
            if any(p == relative or p.startswith(relative + '/') for p in tracked):
                continue
            outputs.append(copy / relative)
    exclusions = ''.join('(require-not (subpath ' + json.dumps(str(p)) + '))' for p in outputs)
    guard = '\n(deny file-write* (require-all (subpath ' + json.dumps(str(copy)) + ')' + exclusions + '))\n'
    control = scratch.parent / ('dependency-control-' + scratch.name) if run_user else scratch / 'dependency-control'
    return {'root': copy, 'environment': dependencies.environment(scratch / 'state-root/dependencies', create=False), 'guard': guard,
        'source_digest': source_digest(copy, tracked), 'tracked': tracked,
        'preparation': json.loads((control / 'preparation.json').read_text())}


def attach(profile, containment, prepared):
    if not prepared:
        return profile
    containment['dependency_preparation'] = prepared['preparation']
    containment['command_worktree'] = str(prepared['root'])
    return profile + prepared['guard']


def check(prepared):
    if prepared and source_digest(prepared['root'], prepared['tracked']) != prepared['source_digest']:
        raise OSError('dependency.verification_source_changed')


def source_digest(root, files):
    digest = hashlib.sha256()
    for name in sorted(files):
        path = Path(root) / name
        digest.update(name.encode())
        digest.update(str(stat.S_IMODE(path.lstat().st_mode) if path.exists() or path.is_symlink() else None).encode())
        if path.is_symlink():
            digest.update(os.path.relpath(path.resolve(), Path(root).resolve()).encode())
        elif path.is_file():
            digest.update(path.read_bytes())
        else:
            digest.update(b'<missing>')
    return digest.hexdigest()
