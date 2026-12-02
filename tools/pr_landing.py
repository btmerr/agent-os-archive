"""Compose, prove and push an exact PR merge in a disposable checkout."""

import json
from contextlib import contextmanager
import os
from pathlib import Path
import re
import runpy
import subprocess
from tempfile import TemporaryDirectory


@contextmanager
def image_stage(root, candidate):
    """The image recipe requires a detached worktree's file-form .git marker."""
    git = ['git', '-c', 'core.hooksPath=/dev/null', '-c', 'core.fsmonitor=false']
    with TemporaryDirectory(prefix='agentos-landing-image-') as directory:
        stage = Path(directory) / 'candidate'
        subprocess.run([*git, 'worktree', 'add', '--quiet', '--detach', str(stage), candidate],
                       cwd=root, check=True, capture_output=True, text=True)
        try:
            yield stage
        finally:
            subprocess.run([*git, 'worktree', 'remove', str(stage)],
                           cwd=root, check=True, capture_output=True, text=True)


def gate_transport(root, base, candidate, *, python, state, modules=None):
    """Reuse deployment's exact-image transport for wide operator proofs.

    ``modules`` is an exact lane list that replaces the impacted selection.
    """
    from agentos.deploy import Deployer, DeployConfig, FLY_OFFLOAD_MODULES
    from agentos.release_checks import candidate_scope
    if modules is None:
        scope = candidate_scope(Path(root), base, candidate)
        if scope.get('kind') != 'focused':
            return [], None  # the normal gate reports the missing obligation
        modules = scope.get('modules', [])
    modules = list(dict.fromkeys([*modules, 'test_mission_contract', 'test_structure_ratchet_lane']))
    whole = [name for name in modules if '.' not in name and not name.startswith('tools/')]
    if len(whole) < FLY_OFFLOAD_MODULES:
        return [], None
    installer = runpy.run_path(str(Path(__file__).with_name('install-continuous-deploy.py')))
    defaults = installer['resolved_deploy_posture'](os.environ)
    names = ('AGENTOS_FLY_GATE_IMAGE', 'AGENTOS_FLY_GATE_APP', 'AGENTOS_FLY_GATE_REGION')
    prior = {name: os.environ.get(name) for name in names}
    try:
        for name in names:
            if name in defaults:
                os.environ.setdefault(name, defaults[name])
        deployer = Deployer(DeployConfig(repo=Path(root), python=Path(python), state_root=Path(state)))
        with image_stage(root, candidate) as stage:
            options, token = deployer._prepare_fly_gate(candidate, stage)
        environment = deployer.gate_environment()
        if options:
            environment['FLY_API_TOKEN'] = token
        return options, environment
    finally:
        for name, value in prior.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


def merge(root, number, extra, *, gate, run=None):
    """Land one reviewed PR: a train of one."""
    return merge_train(root, [number], extra, gate=gate, run=run)


def merge_train(root, numbers, extra, *, gate, run=None):
    """Compose the listed PRs onto main in order, prove them under one gate, push once.

    Each PR becomes its own merge commit (never a squash), so GitHub records
    each as merged when the composed tip reaches main. A composition conflict
    names the PR and lands nothing; a red gate lands nothing.
    """
    numbers = [str(number) for number in numbers]
    verb = 'mergetrain' if len(numbers) > 1 else 'mergepr'
    if not numbers or any(not re.fullmatch(r'[1-9][0-9]*', number) for number in numbers):
        print(f'{verb} requires positive PR numbers')
        return 2
    if len(set(numbers)) != len(numbers):
        print(f'{verb} requires distinct PR numbers')
        return 2
    run = run or subprocess.run
    options = list(extra or ['--merge'])
    if any(value not in {'--merge', '--delete-branch'} for value in options):
        print(f'{verb} accepts --merge and optional --delete-branch; no gate bypass or alternate repository')
        return 2
    root = Path(root)

    def command(argv, cwd=root):
        result = run(argv, cwd=cwd, capture_output=True, text=True)
        if result.returncode:
            operation = argv[5] if argv[0] == 'git' and argv[1] == '-c' else argv[1]
            raise RuntimeError(f'{argv[0]} {operation} failed (exit {result.returncode})')
        return (result.stdout or '').strip()

    def git(*args, cwd=root):
        return command(['git', '-c', 'core.hooksPath=/dev/null', '-c', 'core.fsmonitor=false', *args], cwd)

    def observe(number):
        return json.loads(command(['gh', 'pr', 'view', number, '--json',
            'state,title,headRefOid,headRefName,baseRefName,isCrossRepository']))

    try:
        requested = {number: observe(number) for number in numbers}
        if all(view['state'] == 'MERGED' for view in requested.values()):
            print(f'PR #{", #".join(numbers)} already merged; no new landing or proof was performed')
            return 0
        for number, view in requested.items():
            if view['state'] != 'OPEN' or view['baseRefName'] != 'main':
                print(f'{verb} requires open PRs targeting main; PR #{number} is '
                      f'{view["state"]} against {view["baseRefName"]}. Retry without it.')
                return 2
            if not isinstance(view['headRefOid'], str) or not re.fullmatch(r'[0-9a-f]{40}', view['headRefOid']):
                raise ValueError(f'invalid PR head object id for #{number}')
        heads = {number: view['headRefOid'] for number, view in requested.items()}
        origin = git('remote', 'get-url', 'origin')
        author = git('var', 'GIT_AUTHOR_IDENT').split(' <', 1)
        name, email = author[0], author[1].split('>', 1)[0]
        with TemporaryDirectory(prefix='agentos-mergepr-') as directory:
            clone = Path(directory) / 'candidate'
            git('clone', '--quiet', '--no-hardlinks', '--no-checkout', str(root), str(clone))
            git('remote', 'set-url', 'origin', origin, cwd=clone)
            git('fetch', '--quiet', 'origin', 'main', cwd=clone)
            base = git('rev-parse', 'FETCH_HEAD', cwd=clone)
            for number in numbers:
                git('fetch', '--quiet', 'origin', f'pull/{number}/head', cwd=clone)
                if git('rev-parse', 'FETCH_HEAD', cwd=clone) != heads[number]:
                    print(f'{verb} refused: PR #{number} head changed before composition')
                    return 2
            git('checkout', '--quiet', '-b', 'verified-landing', base, cwd=clone)
            merges = []
            for number in numbers:
                try:
                    git('-c', f'user.name={name}', '-c', f'user.email={email}', 'merge', '--no-ff', '-m',
                        f'Merge PR #{number}: {requested[number]["title"]}', heads[number], cwd=clone)
                except RuntimeError:
                    onto = f'the train after PR #{merges[-1][0]}' if merges else 'origin/main'
                    conflicted = git('diff', '--name-only', '--diff-filter=U', cwd=clone).split()
                    print(f'{verb} refused: PR #{number} does not compose onto {onto} '
                          f'(conflicts: {", ".join(conflicted) or "unknown"}); nothing landed, retry without it')
                    return 3
                merges.append((number, git('rev-parse', 'HEAD', cwd=clone)))
            candidate = merges[-1][1]
            if gate(clone, base, candidate):
                print(f'{verb} refused: the composed candidate did not pass its required gate; nothing landed')
                return 3
            if git('rev-parse', 'HEAD', cwd=clone) != candidate or git('status', '--porcelain', cwd=clone):
                print(f'{verb} refused: verification changed the candidate checkout')
                return 3
            if (git('remote', 'get-url', 'origin', cwd=clone) != origin
                    or git('remote', 'get-url', '--push', '--all', 'origin', cwd=clone).splitlines() != [origin]):
                print(f'{verb} refused: verification changed the push destination')
                return 3
            for number in numbers:
                current = observe(number)
                if current['headRefOid'] != heads[number] or current['state'] != 'OPEN':
                    print(f'{verb} refused: PR #{number} changed during verification')
                    return 2
            # Normal fast-forward rules reject a concurrent main change. Push
            # the tested object itself, never ask GitHub to recompose it later.
            git('push', '--quiet', 'origin', f'{candidate}:refs/heads/main', cwd=clone)
            print(f'PUSHED {candidate}')
            for number, merged in merges:
                print(f'MERGED PR #{number} via {merged}')
            for number in numbers if '--delete-branch' in options else ():
                if requested[number]['isCrossRepository']:
                    continue
                branch = requested[number]['headRefName']
                if branch == 'main':
                    raise RuntimeError('refusing to delete main')
                # Deletion is explicitly requested and compare-and-swap bound
                # to the reviewed tip; new work on the branch is preserved.
                git('push', '--quiet', f'--force-with-lease=refs/heads/{branch}:{heads[number]}',
                    'origin', f':refs/heads/{branch}', cwd=clone)
        return 0
    except (RuntimeError, OSError, ValueError, KeyError, IndexError) as error:
        print(f'{verb} stopped: {error}')
        return 2
