"""Execution seam for supervised mission processes."""

from __future__ import annotations

from pathlib import Path, PurePosixPath
from typing import Protocol, TYPE_CHECKING

from ..execution_contract import inject_active_obligation_block
from . import process
from .process import ProcessHandle, SupervisorAttachment
from .claude import ClaudePermissionLaunch
from .claude_process import ClaudeProcessAuthority

if TYPE_CHECKING:
    from .codex import CodexAppServerLaunch
    from .codex_process import CodexProcessAuthority


class Executor(Protocol):
    def launch(
        self, *, run_node_id: str, run_dir: Path, argv: list[str], cwd: Path,
        prompt: str, environment: dict[str, str] | None = None,
        timeout_seconds: float, poll_interval_seconds: float = 0.25,
        stdin_mode: str = "prompt", setup_artifacts: tuple[str, ...] = (),
        attachment: dict[str, object] | None = None,
        obligation_block: dict[str, object] | None = None,
        resource_limits:
            dict[str, object] | None = None,
        credential_environment_keys: tuple[str, ...] = (),
        claude_launch: ClaudePermissionLaunch | None = None,
        claude_authority: ClaudeProcessAuthority | None = None,
        codex_launch: CodexAppServerLaunch | None = None,
        codex_authority: CodexProcessAuthority | None = None,
    ) -> ProcessHandle: ...

    def matching_supervisors(
        self, *, run_dir: Path, mission_id: str, reservation_id: str,
        run_node_id: str,
    ) -> list[SupervisorAttachment]: ...

    def supervisor_alive(self, handle: ProcessHandle) -> bool: ...

    def cancel(self, handle: ProcessHandle, *, force: bool = False) -> object: ...


class LocalExecutor:
    """Thin delegation to the existing local process implementation."""

    def launch(
        self, *, run_node_id: str, run_dir: Path, argv: list[str], cwd: Path,
        prompt: str, environment: dict[str, str] | None = None,
        timeout_seconds: float, poll_interval_seconds: float = 0.25,
        stdin_mode: str = "prompt", setup_artifacts: tuple[str, ...] = (),
        attachment: dict[str, object] | None = None,
        obligation_block: dict[str, object] | None = None,
        resource_limits: dict[str, object] | None = None,
        credential_environment_keys: tuple[str, ...] = (),
        claude_launch: ClaudePermissionLaunch | None = None,
        claude_authority: ClaudeProcessAuthority | None = None,
        codex_launch: CodexAppServerLaunch | None = None,
        codex_authority: CodexProcessAuthority | None = None,
    ) -> ProcessHandle:
        if obligation_block is not None:
            prompt = inject_active_obligation_block(prompt, obligation_block)
        kwargs = {
            "run_node_id": run_node_id, "run_dir": run_dir, "argv": argv,
            "cwd": cwd, "prompt": prompt, "environment": environment,
            "timeout_seconds": timeout_seconds,
            "poll_interval_seconds": poll_interval_seconds,
            "stdin_mode": stdin_mode, "setup_artifacts": setup_artifacts,
        }
        if resource_limits is not None:
            kwargs["resource_limits"] = resource_limits
        if credential_environment_keys:
            kwargs["credential_environment_keys"] = credential_environment_keys
        if claude_launch is not None or claude_authority is not None:
            kwargs.update(claude_launch=claude_launch, claude_authority=claude_authority)
        if codex_launch is not None or codex_authority is not None:
            kwargs.update(codex_launch=codex_launch, codex_authority=codex_authority)
        if attachment is not None:
            kwargs["attachment"] = attachment
        return process.launch(**kwargs)

    def matching_supervisors(
        self, *, run_dir: Path, mission_id: str, reservation_id: str,
        run_node_id: str,
    ) -> list[SupervisorAttachment]:
        return process.matching_supervisors(
            run_dir=run_dir, mission_id=mission_id,
            reservation_id=reservation_id, run_node_id=run_node_id,
        )

    def supervisor_alive(self, handle: ProcessHandle) -> bool:
        return handle.supervisor_alive()

    def cancel(self, handle: ProcessHandle, *, force: bool = False) -> object:
        if force:
            return handle.kill_supervisor()
        return handle.cancel()


# Locked dependency preparation belongs to the supervised execution lifecycle.
import hashlib
import json
import os
import shlex
import shutil
import subprocess
import sys
from types import SimpleNamespace

VERSION = 1
LOCKS = {'pnpm-lock.yaml': 'pnpm', 'package-lock.json': 'npm',
         'yarn.lock': 'yarn', 'uv.lock': 'uv'}


def environment(root, *, create=True):
    root = Path(root)
    if root.is_symlink():
        raise ValueError('dependency.scratch_symlink')
    if create:
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
    names = ('cache', 'data', 'config', 'pnpm-store', 'npm-cache', 'yarn-cache',
             'uv-cache', 'uv-project', 'pip-cache', 'home')
    for name in names:
        path = root / name
        if path.is_symlink():
            raise ValueError('dependency.scratch_symlink')
        if create:
            path.mkdir(exist_ok=True, mode=0o700)
    return {
        'XDG_CACHE_HOME': str(root / 'cache'), 'XDG_DATA_HOME': str(root / 'data'),
        'XDG_CONFIG_HOME': str(root / 'config'),
        # pnpm 11+ reads only pnpm_config_*; without an explicit store it
        # probes the project root with a temporary file. pnpm 10 and older
        # still read npm_config_store_dir.
        'pnpm_config_store_dir': str(root / 'pnpm-store'),
        # Verification refuses any hard-link alias in the candidate tree, and
        # pnpm falls back to hard links when it cannot clone. Clone or copy.
        'pnpm_config_package_import_method': 'clone-or-copy',
        'npm_config_store_dir': str(root / 'pnpm-store'),
        'npm_config_cache': str(root / 'npm-cache'),
        'YARN_CACHE_FOLDER': str(root / 'yarn-cache'),
        'UV_CACHE_DIR': str(root / 'uv-cache'),
        'UV_PROJECT_ENVIRONMENT': str(root / 'uv-project'),
        'PIP_CACHE_DIR': str(root / 'pip-cache'),
        'AGENTOS_DEPENDENCY_RUNTIME_VERSION': str(VERSION),
    }


def pnpm_lock_rule():
    """pnpm 12 locks every store through one fixed per-user folder in /tmp
    and ignores TMPDIR (pnpm/crates/fs/src/secure_temp_lock.rs). pnpm opens
    those lock files without following symlinks and checks their owner and
    link count, so allow writes to that one folder only. Create it here
    first so it is always a real directory owned by this user."""
    folder = Path(os.path.realpath('/tmp')) / f'pnpm-store-operation-locks-{os.geteuid()}'
    try:
        folder.mkdir(mode=0o700)
    except FileExistsError:
        pass
    if folder.is_symlink() or not folder.is_dir() or folder.stat().st_uid != os.geteuid():
        raise ValueError('dependency.pnpm_lock_folder_unsafe')
    return '\n(allow file-write* (subpath ' + json.dumps(str(folder)) + '))\n'


def git(root, *args, allow_other_owner=False):
    from agentos.git_inspection import capture, READ_ONLY_CONFIG, READ_ONLY_ENV, GitInspectionError
    try:
        return capture(list(args), cwd=root, operation='dependency_inspection', stage='dependency_runtime',
                       config=(*READ_ONLY_CONFIG, *(
                           ("-c", "safe.directory=" + str(Path(root).resolve()))
                           if allow_other_owner else ())), env=READ_ONLY_ENV)
    except GitInspectionError as exc:
        raise OSError('dependency.git_inspection_failed') from exc


def _static_project_dir(directory):
    """A project folder the remote request may carry: relative, inside the
    worktree and free of shell expansion. A command that `cd`s into a
    temporary folder (`cd "$d"`) names no project to prepare; carrying it
    made every remote launch fail remote.request.dependency_projects_invalid
    (2026-11-04, the autonomy trial's Follow-up 1)."""
    path = PurePosixPath(directory)
    return not (path.is_absolute() or '..' in path.parts or any(c in directory for c in '$`\x00'))


def requested_projects(commands):
    projects = set()
    for command in commands:
        try:
            words = (shlex.split(command[command.index('-c') + 1])
                if command and Path(command[0]).name in ('sh', 'bash', 'zsh') and '-c' in command
                else list(command))
        except (ValueError, IndexError):
            continue
        directory = '.'
        for index, word in enumerate(words):
            if word == 'cd' and index + 1 < len(words):
                directory = words[index + 1]
            manager = Path(word).name
            if manager in ('make', 'pytest', 'python', 'python3') and _static_project_dir(directory):
                projects.add(('uv', directory))
            if manager not in ('pnpm', 'npm', 'yarn', 'uv'):
                continue
            root = directory
            for flag in ('--dir', '--prefix', '--cwd', '--directory', '--project'):
                if index + 2 < len(words) and words[index + 1] == flag:
                    root = words[index + 2]
            if _static_project_dir(root):
                projects.add((manager, root))
    return tuple(sorted(projects))


def plan(worktree, projects):
    """Discover tracked locks only; never execute repository discovery code."""
    if not projects:
        return []
    tracked = set(git(worktree, 'ls-files', '-z').decode().split('\0'))
    result = []
    for manager, directory in projects:
        if (manager not in LOCKS.values() or Path(directory).is_absolute()
                or '..' in Path(directory).parts or any(c in directory for c in '$`\x00')):
            raise ValueError('dependency.project_invalid')
        name = str(Path(directory) / next(k for k, v in LOCKS.items() if v == manager))
        if name not in tracked:
            continue  # A project added by the executor has no base lock yet.
        path = Path(worktree) / name
        if path.is_symlink() or not path.resolve().is_relative_to(Path(worktree).resolve()):
            raise ValueError('dependency.lock_outside_worktree')
        if not path.is_file():
            raise ValueError('dependency.lock_missing')
        result.append({'manager': manager, 'directory': str(path.parent),
            'lock': name, 'sha256': hashlib.sha256(path.read_bytes()).hexdigest()})
    return result


def source_state(worktree, *, allow_other_owner=False):
    # Include untracked non-ignored files and content, not just filenames.
    status = git(worktree, 'status', '--porcelain=v1', '-z', '--untracked-files=all', allow_other_owner=allow_other_owner)
    diff = git(worktree, 'diff', '--no-ext-diff', '--no-textconv', '--binary', 'HEAD', allow_other_owner=allow_other_owner)
    files = git(worktree, 'ls-files', '--others', '--exclude-standard', '-z', allow_other_owner=allow_other_owner).decode().split('\0')
    digest = hashlib.sha256(git(worktree, 'rev-parse', 'HEAD', allow_other_owner=allow_other_owner) + status + diff)
    for name in sorted(filter(None, files)):
        path = Path(worktree) / name
        digest.update(name.encode())
        if path.is_symlink():
            digest.update(os.readlink(path).encode())
        elif path.is_file():
            with path.open('rb') as stream:
                for chunk in iter(lambda: stream.read(1024 * 1024), b''):
                    digest.update(chunk)
    return digest.hexdigest()


def prepare(context, env, *, run_user=None, control_root=None, timeout_seconds=600):
    """Prepare declared managers before a provider starts, preserving sources."""
    from . import sandbox
    commands = plan(context.worktree, context.dependency_projects)
    root = context.run_dir / 'state-root' / 'dependencies'
    record = {'version': VERSION, 'worktree': str(context.worktree), 'packages': commands,
              'status': 'ready', 'steps': []}
    control = Path(control_root) if control_root is not None else context.run_dir / 'dependency-control'
    if control.is_symlink():
        raise ValueError('dependency.control_symlink')
    control.mkdir(exist_ok=run_user is None, mode=0o700)
    record_path = control / 'preparation.json'
    package_env = {'PATH': env['PATH'], 'HOME': str(root / 'home'),
        'TMPDIR': str(root / 'cache'), 'LANG': 'en_US.UTF-8', 'CI': 'true',
        'PYTHONDONTWRITEBYTECODE': '1', **environment(root)}
    package_env.update({key: env[key] for key in (
        'HTTPS_PROXY', 'HTTP_PROXY', 'ALL_PROXY', 'NO_PROXY',
        'https_proxy', 'http_proxy', 'all_proxy', 'no_proxy') if key in env})
    if run_user is not None:
        from . import verify
        if control.is_relative_to(context.run_dir):
            raise ValueError('dependency.control_must_remain_trusted')
        package_env.update(verify._machine_cell_child_env(verify.MACHINE_CELL_PROVIDER))
        verify._grant_scratch(context.run_dir, run_user)
    try:
        for item in commands:
            manager = item['manager']
            executable = shutil.which(manager, path=env['PATH'])
            if not executable:
                raise ValueError('dependency.tool_unavailable:' + manager)
            arguments = {'pnpm': ['install', '--frozen-lockfile'], 'npm': ['ci'],
                'yarn': ['install', '--frozen-lockfile'], 'uv': ['sync', '--all-groups', '--locked']}[manager]
            if not context.network:
                if manager == 'uv': package_env['UV_OFFLINE'] = '1'
                else: arguments.append('--offline')
            argv = [executable, *arguments]
            capability = (None if context.inherited_write_containment
                          else sandbox.host_write_sandbox_capability())
            if capability is not None and capability.name == 'bubblewrap':
                argv = bubblewrap_preparation(argv, context, control, package_env)
            elif capability is not None:
                profile = control / 'prepare.sbpl'
                if not capability.os_enforced:
                    raise ValueError('dependency.sandbox_unavailable')
                base_profile = getattr(context, 'preparation_profile', None) or sandbox.build_profile(worktree=context.worktree,
                    run_dir=context.run_dir, network=context.network,
                    egress_contained=bool(package_env.get('HTTPS_PROXY')))
                profile.write_text(base_profile +
                    ('\n(deny network*)\n' if not context.network else '') +
                    '\n(deny file-write* (subpath ' + json.dumps(str(control)) + '))\n' +
                    '\n(deny file-write* (subpath ' + json.dumps(git(context.worktree, 'rev-parse', '--absolute-git-dir').decode().strip()) + '))\n' +
                    '\n(deny file-write-unlink (literal ' + json.dumps(str(context.run_dir)) + '))\n' +
                    (pnpm_lock_rule() if manager == 'pnpm' else ''))
                argv = sandbox.wrap_argv(argv, profile_path=profile)
            before = source_state(context.worktree, allow_other_owner=run_user is not None)
            index = len(record['steps'])
            if run_user is None:
                with (control / f'prepare-{index}.log').open('wb') as output:
                    result = subprocess.run(argv, cwd=item['directory'], env=package_env,
                        stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT, check=False)
                exit_code = result.returncode
            else:
                for name in (f'prepare-{index}.log', f'prepare-{index}.stderr'):
                    (control / name).touch(mode=0o600, exist_ok=False)
                result = verify._run_contained_process(argv, cwd=Path(item['directory']), env=package_env,
                    timeout=timeout_seconds, run_user=run_user,
                    stdout_path=control / f'prepare-{index}.log', stderr_path=control / f'prepare-{index}.stderr')
                if result.run_user != run_user:
                    raise ValueError('dependency.run_user_unenforced')
                exit_code = result.exit_code
            unchanged = source_state(context.worktree, allow_other_owner=run_user is not None) == before
            record['steps'].append({**item, 'exit_code': exit_code,
                                    'source_unchanged': unchanged})
            if not unchanged:
                raise ValueError('dependency.preparation_changed_source')
            if exit_code:
                raise ValueError('dependency.preparation_failed:' + manager)
    except Exception as exc:
        record.update(status='failed', error=str(exc))
        raise
    finally:
        record_path.write_text(json.dumps(record, indent=2) + '\n')


def bubblewrap_preparation(argv, context, control, package_env):
    """Linux: the Seatbelt preparation profile's limits through bubblewrap.

    Writes reach only the worktree, the run directory and a private /tmp;
    the control record and the Git directory are read-only, and an offline
    preparation gets an empty network namespace. A Seatbelt verification
    profile or the egress cell has no bubblewrap form here, so either one
    refuses rather than running with weaker limits.
    """
    from . import linux_sandbox
    if getattr(context, 'preparation_profile', None) or package_env.get('HTTPS_PROXY'):
        raise ValueError('dependency.sandbox_unavailable')
    git_dir = git(context.worktree, 'rev-parse', '--absolute-git-dir').decode().strip()
    return linux_sandbox.contained_argv(
        argv, worktree=context.worktree, run_dir=context.run_dir,
        read_only=(control, git_dir), network=bool(context.network))


def bootstrap_argv(argv, cwd, run_dir, env):
    """The supervisor still owns the process group throughout preparation."""
    raw = env.get('AGENTOS_DEPENDENCY_PREPARATION')
    if not raw or not json.loads(raw).get('projects'):
        return argv
    package_root = str(Path(__file__).resolve().parents[2])
    code = ('import sys; sys.path.insert(0,' + repr(package_root) + '); '
            'from agentos.runner.executor import bootstrap; bootstrap()')
    return [sys.executable, '-I', '-B', '-c', code, str(cwd), str(run_dir), *argv]


def bootstrap():
    worktree, run_dir, *argv = sys.argv[1:]
    declaration = json.loads(os.environ['AGENTOS_DEPENDENCY_PREPARATION'])
    context = SimpleNamespace(worktree=Path(worktree), run_dir=Path(run_dir),
        dependency_projects=declaration['projects'], network=declaration['network'],
        inherited_write_containment=declaration['contained'])
    try:
        prepare(context, os.environ)
    except Exception as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(70) from exc
    os.execvpe(argv[0], argv, dict(os.environ))


def discard_remote_cache(run_dir):
    """After confirmed process death, return evidence without disposable caches."""
    root = Path(run_dir)
    cache = root / 'engine/state-root/dependencies'
    for path in (root / 'engine', root / 'engine/state-root', cache):
        if path.is_symlink():
            raise OSError('dependency.remote_cache_alias')
    if cache.is_dir():
        shutil.rmtree(cache)
