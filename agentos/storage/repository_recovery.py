"""Capture explicitly registered Git checkouts without executing hooks or following links."""

import hashlib
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import re

from .database import StorageError


def git(root, arguments, *, output=None):
    environment = {**os.environ, 'GIT_OPTIONAL_LOCKS': '0', 'GIT_TERMINAL_PROMPT': '0'}
    command = ['git', '-c', 'core.fsmonitor=false', '-c', 'core.hooksPath=/dev/null', '-C', str(root), *arguments]
    result = subprocess.run(command, env=environment, stdin=subprocess.DEVNULL,
        stdout=output if output is not None else subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=60)
    if result.returncode:
        raise StorageError('storage.repository_capture_failed')
    if output is None and len(result.stdout) > 64 * 1024**2:
        raise StorageError('storage.repository_inventory_limit')
    return result.stdout


def capture(state, destination, discovered, *, max_files=500000, max_bytes=100 * 1024**3):
    from agentos.repositories import RepositoryRegistry
    from .native_backup import copy_file, file_record, write_json

    roots = set(discovered)
    roots.update(Path(row['root']).expanduser() for row in RepositoryRegistry(state)._load().values())
    if len(roots) > 1000:
        raise StorageError('storage.repository_inventory_limit')
    files, items, unresolved, total = {}, [], [], 0
    destination.mkdir(parents=True, exist_ok=True, mode=0o700)
    (destination / 'repository-recovery').mkdir(mode=0o700)
    for index, root in enumerate(sorted(roots)):
        relative = f'repository-recovery/{index}'
        target = destination / relative
        target.mkdir(parents=True, mode=0o700)
        if not root.is_absolute() or root.resolve() != root.absolute() or not root.is_dir():
            unresolved.append({'root': str(root), 'code': 'repository_root_unavailable_or_symlink'})
            continue
        try:
            pointer = root / '.git'
            if pointer.is_file() and not pointer.is_symlink() and pointer.stat().st_size < 65536:
                content = pointer.read_text().strip()
                if content.startswith('gitdir: '):
                    dependency = root / content.removeprefix('gitdir: ')
                    if not dependency.is_dir():
                        unresolved.append({'root': str(root), 'git_directory': str(dependency),
                            'code': 'git_directory_unavailable'})
                        continue
            before = fingerprint(root)
            head = git(root, ['rev-parse', 'HEAD']).decode().strip()
            common = git(root, ['rev-parse', '--path-format=absolute', '--git-common-dir']).decode().strip()
            paths = git(root, ['ls-files', '-z', '--cached', '--others']).split(b'\0')
            unmerged = git(root, ['ls-files', '--unmerged', '-z'])
            git(root, ['bundle', 'create', str(target / 'repository.bundle'), '--all', 'HEAD'])
            (target / 'repository.bundle').chmod(0o600)
            with (target / 'staged.patch').open('xb') as output:
                os.chmod(output.name, 0o600)
                git(root, ['diff', '--cached', '--binary', '--full-index', '--no-ext-diff', '--no-textconv'], output=output)
            links, absent, copied, executable = {}, [], [], []
            if len(paths) > 500000:
                raise StorageError('storage.repository_inventory_limit')
            for name in sorted(set(paths) - {b''}):
                path = Path(os.fsdecode(name))
                if path.is_absolute() or '..' in path.parts:
                    raise StorageError('storage.repository_path_invalid')
                source = root / path
                if source.is_symlink():
                    links[str(path)] = os.readlink(source)
                elif not source.exists():
                    absent.append(str(path))
                elif source.is_dir():
                    unresolved.append({'root': str(root), 'path': str(path), 'code': 'submodule_requires_separate_capture'})
                else:
                    total += source.stat().st_size
                    if total > max_bytes or len(files) >= max_files:
                        raise StorageError('storage.repository_inventory_limit')
                    key = f'{relative}/working/{path.as_posix()}'
                    files[key] = copy_file(source, destination / key)
                    copied.append(path.as_posix())
                    if source.stat().st_mode & 0o100:
                        executable.append(path.as_posix())
            after = fingerprint(root)
            if before != after or git(root, ['rev-parse', 'HEAD']).decode().strip() != head:
                raise StorageError('storage.repository_changed_during_capture')
            if unmerged:
                unresolved.append({'root': str(root), 'code': 'unmerged_index_requires_reconciliation'})
            item = {'root': str(root), 'directory': relative, 'head': head, 'working_files': copied,
                'owner_executable_files': executable,
                'git_common_directory': common, 'git_dependency_resolution': 'self_contained_bundle',
                'deleted_working_paths': absent, 'symlinks_not_followed': links,
                'ignored_files_included': True,
                'state_sha256': before, 'bundle_includes_all_refs': True}
            write_json(target / 'checkout.json', item)
            for name in ('repository.bundle', 'staged.patch', 'checkout.json'):
                with (target / name).open('rb') as durable:
                    os.fsync(durable.fileno())
                record = file_record(target / name)
                total += record['bytes']
                if total > max_bytes or len(files) >= max_files:
                    raise StorageError('storage.repository_inventory_limit')
                files[f'{relative}/{name}'] = record
            items.append(item)
        except (OSError, UnicodeError, subprocess.TimeoutExpired, StorageError):
            unresolved.append({'root': str(root), 'code': 'repository_capture_incomplete',
                'git_pointer_retained_in_host_files': root.is_relative_to(state)})
    return {'items': items, 'unresolved': unresolved, 'files': files,
        'external_git_directories_copied': False, 'automatic_checkout_activation': False}


def fingerprint(root):
    digest = hashlib.sha256()
    for args in (['status', '--porcelain=v1', '-z', '--untracked-files=all'],
                 ['for-each-ref', '--format=%(refname) %(objectname)'],
                 ['diff', '--binary', '--full-index', '--no-ext-diff', '--no-textconv'],
                 ['diff', '--cached', '--binary', '--full-index', '--no-ext-diff', '--no-textconv']):
        digest.update(git(root, args))
    return digest.hexdigest()


def verify(root, inventory):
    """Verify bundled objects and the staged index in disposable directories only."""
    verified = 0
    for item in inventory['repositories']['items']:
        if (not re.fullmatch(r'repository-recovery/[0-9]+', item['directory'])
                or not re.fullmatch(r'[0-9a-f]{40}|[0-9a-f]{64}', item['head'])):
            raise StorageError('storage.repository_manifest_invalid')
        source = root / item['directory']
        with TemporaryDirectory(prefix='aos-repository-restore-') as temporary:
            target = Path(temporary)
            git(target, ['clone', '--no-checkout', '--no-local', str(source / 'repository.bundle'), 'checkout'])
            checkout = target / 'checkout'
            git(checkout, ['cat-file', '-e', item['head'] + '^{commit}'])
            git(checkout, ['read-tree', item['head']])
            if (source / 'staged.patch').stat().st_size:
                git(checkout, ['apply', '--cached', '--binary', str(source / 'staged.patch')])
            git(checkout, ['fsck', '--full', '--no-reflogs'])
            verified += 1
    return verified
