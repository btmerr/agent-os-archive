"""Private host recovery inventory with bounded capture and no followed symlinks."""

import json
import os
from contextlib import ExitStack
from fnmatch import fnmatchcase
from pathlib import Path
import stat

from .database import StorageError

FILES = ('policy.json', 'repositories.json', 'hosts.json', 'epoch.json',
         'agent-token', 'claude-oauth-token', 'fly-api-token', 'grok-api-key')
TREES = ('runs', 'oracle-streams', 'planning-streams', 'archive', 'secrets', 'worktrees', 'auth',
         'audit')
MAX_FILES, MAX_BYTES = 500000, 100 * 1024**3
# Disposable material inside a run directory: contained-verification scratch
# copies of the candidate, the executor's throwaway state root, and engine
# CLI homes. They are recreated from the candidate and the engine install, so
# they are not recovery authority. On 2026-10-07 they held 965,000 of the
# 968,000 files under runs/ and pushed every checkpoint over MAX_FILES.
RUN_SCRATCH = ('verification', 'state-root', 'codex-home', 'opencode-config', 'claude-home')
SIZE_ENTRY_LIMIT = 2000
CONFIG_BYTE_LIMIT = 1024 * 1024
CONFIG_FILES = ('postgres.json', 'repositories.json', 'hosts.json',
                'library-sources.json', 'publication-targets.json')
EXCLUSIONS = (
    ('*.lock', 'Process coordination locks are recreated at startup.'),
    ('*.db-wal', 'SQLite WAL belongs to the database snapshot, not an independent restore.'),
    ('*.db-shm', 'SQLite shared memory is recreated when the database opens.'),
    ('*.sqlite3-wal', 'SQLite WAL belongs to the database snapshot, not an independent restore.'),
    ('*.sqlite3-shm', 'SQLite shared memory is recreated when the database opens.'),
    ('*.log', 'Diagnostic logs are not recovery authority.'),
    ('logs', 'Diagnostic logs are not recovery authority.'),
    ('fly-gate-build-metadata-*.json', 'Build metadata can be regenerated from the named revision.'),
    ('planning-snapshots', 'Planning snapshots are derived from retained planning streams.'),
    ('deploy-candidates', 'Candidate checkouts can be recreated from source control.'),
    ('diagnostics-candidates', 'Candidate checkouts can be recreated from source control.'),
    ('operator-checkpoints', 'Operator checkpoints are observations, not recovery authority.'),
    ('visual-capture-runs', 'Visual proof scratch runs are not recovery authority.'),
)


def _local_path(root, path):
    """Only inspect paths under root, without traversing a symlink parent."""
    try:
        relative = path.relative_to(root)
    except ValueError:
        return False
    for parent in relative.parents:
        if (root / parent).is_symlink():
            return False
    return True


def _bounded_size(root, path, *, remote=False):
    result = {'bytes': 0, 'entries': 0, 'entry_limit': SIZE_ENTRY_LIMIT,
              'truncated': False, 'status': 'not_inspected'}
    if remote or not _local_path(root, path):
        return result
    try:
        with ExitStack() as opened:
            pending = [iter((path,))]
            while pending:
                item = next(pending[-1], None)
                if item is None:
                    pending.pop()
                    continue
                if result['entries'] >= SIZE_ENTRY_LIMIT:
                    result['truncated'] = True
                    break
                metadata = item.lstat() if isinstance(item, Path) else item.stat(follow_symlinks=False)
                result['entries'] += 1
                if stat.S_ISREG(metadata.st_mode):
                    result['bytes'] += metadata.st_size
                elif stat.S_ISDIR(metadata.st_mode):
                    pending.append(opened.enter_context(os.scandir(item)))
            result['status'] = 'measured'
    except FileNotFoundError:
        result['status'] = 'absent_or_changed'
    except OSError:
        result.update(status='unavailable', truncated=True)
    return result


def _configuration(root, name, errors):
    """Read configuration bytes only; never follow a configuration symlink."""
    try:
        descriptor = os.open(root / name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(descriptor, 'rb') as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ValueError
            content = stream.read(CONFIG_BYTE_LIMIT + 1)
            if len(content) > CONFIG_BYTE_LIMIT:
                raise ValueError
            return json.loads(content)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, UnicodeError):
        errors.append({'path': name, 'reason': 'Configuration unavailable or invalid; paths cannot be reconciled.'})
        return {}


def _configured_paths(value, trail=(), field='', base=None):
    """Include path-valued keys (publication roots), nested fields and lists."""
    if isinstance(value, dict):
        base = value.get('directory', base)
        for key, child in value.items():
            if key.startswith(('/', '~/')):
                yield trail + (key,), key
            yield from _configured_paths(child, trail + (key,), key, base)
    elif isinstance(value, list):
        for index, child in enumerate(value):
            yield from _configured_paths(child, trail + (str(index),), field, base)
    elif isinstance(value, str) and value and '://' not in value:
        path_field = field in ('root', 'path', 'directory', 'file', 'paths', 'directories',
                              'files', 'roots', 'postgres_bin') or field.endswith(
            ('_root', '_path', '_dir', '_file', '_paths', '_dirs', '_files'))
        if path_field or value.startswith(('/', '~/', './', '../')):
            yield trail, str(Path(base) / value) if field == 'files' and isinstance(base, str) else value


def reconcile(state):
    """Recovery responsibilities and top-level partition; adds no captured bytes.

    An owner responsibility names work needed for recovery, not evidence that
    an escrow or a restore has actually been performed.
    """
    root = Path(state).resolve()
    errors, categories = [], []
    configs = {name: _configuration(root, name, errors) for name in CONFIG_FILES}
    postgres = configs['postgres.json']
    postgres = postgres if isinstance(postgres, dict) else {}

    def category(name, location, capture_owner, restore_owner, reason, **extra):
        path = Path(location).expanduser()
        path = Path(os.path.abspath(root / path))
        row = {'name': name, 'path': str(path), 'capture_owner': capture_owner,
               'restore_owner': restore_owner, 'reason': reason, **extra}
        row['size'] = _bounded_size(root, path, remote=extra.get('scope') == 'remote')
        categories.append(row)

    escrow = ('owner.offline_escrow', 'owner.host_recovery')
    category('postgresql_data', postgres.get('data_dir', 'postgres'),
             'storage.native_backup.database', 'storage.native_restore._restore',
             'Database selected by postgres.json; DSN contents are never read here.',
             dsn_file=postgres.get('dsn_file'), size_scope='local files only; not a database size query')
    category('blob_bodies', postgres.get('blobs_dir', 'postgres/bodies'),
             'storage.native_backup.blobs', 'storage.native_restore._restore', 'Content-addressed blob bodies.')
    category('deploy_checkout', 'deploy-checkout', *escrow, 'Deployed source and local checkout state.')
    category('admin_dsn', postgres.get('backup_dsn_file', 'postgres/admin.dsn'),
             *escrow, 'Administrative credentials require owner escrow.')
    category('runtime_dsn', postgres.get('dsn_file', 'postgres/runtime.dsn'),
             'storage.native_backup.configuration', 'owner.host_recovery', 'Runtime database identity and credentials.')
    category('launch_agents', '~/Library/LaunchAgents', *escrow,
             'Launch-agent definitions are named only; never captured or inspected.', scope='remote')
    for name in (*FILES, *TREES):
        category(name, name, 'storage.host_inventory.capture', 'owner.host_recovery',
                 'Existing host capture member; restoration requires owner placement.')
    for name in CONFIG_FILES:
        if name not in FILES:
            category(name, name, *escrow, 'Host configuration requires owner recovery.')
    for name, content in configs.items():
        for trail, location in _configured_paths(content):
            category('configured:' + name + ':' + '/'.join(trail), location, *escrow,
                     'Path named by host configuration; ownership does not imply captured bytes.',
                     source=name, field=list(trail), scope='remote' if name == 'hosts.json' else 'local')
    covered, excluded, unknown = [], [], []
    for entry in sorted(root.iterdir()) if root.is_dir() else ():
        owners = [row for row in categories if row.get('scope') != 'remote'
                  and Path(row['path']).is_relative_to(entry)]
        if owners:
            covered.append({'path': entry.name, 'category': owners[0]['name'],
                            'reason': owners[0]['reason']})
            continue
        if fnmatchcase(entry.name, 'graph.sqlite3.epoch-*-retired*'):
            owner, reason = 'retired_epochs', 'Retired SQLite epoch bytes remain in host capture.'
        elif entry.name in ('graph.sqlite3', 'graph.db', 'operational.db'):
            owner, reason = 'sqlite_databases', 'SQLite graph and operational snapshot recovery.'
        elif entry.name == 'backups':
            owner, reason = 'backup_sets', 'Recovery sets and retained restore evidence require owner retention.'
        else:
            rule = next(((pattern, reason) for pattern, reason in EXCLUSIONS
                         if fnmatchcase(entry.name, pattern)), None)
            if rule:
                excluded.append({'path': entry.name, 'pattern': rule[0], 'reason': rule[1]})
            else:
                unknown.append(entry.name)
            continue
        category(owner + ':' + entry.name, entry, *escrow, reason)
        covered.append({'path': entry.name, 'category': categories[-1]['name'], 'reason': reason})
    return {'state_root': str(Path(state)), 'categories': categories, 'covered_entries': covered,
            'excluded_entries': excluded, 'unknown_entries': unknown, 'configuration_errors': errors,
            'size_entry_limit': SIZE_ENTRY_LIMIT}


def _verify_reconciliation(inventory):
    if 'reconciliation' not in inventory:
        return {'reconciled': False}
    report = inventory['reconciliation']
    if not isinstance(report, dict) or not isinstance(report.get('categories'), list):
        raise StorageError('storage.host_reconciliation_invalid')
    if report.get('unknown_entries') != []:
        raise StorageError('storage.host_inventory_unknown_entries')
    if report.get('configuration_errors'):
        raise StorageError('storage.host_inventory_configuration_unresolved')
    if not report['categories'] or any(
            not isinstance(row, dict) or any(not isinstance(row.get(key), str) or not row[key].strip()
                for key in ('capture_owner', 'restore_owner')) for row in report['categories']):
        raise StorageError('storage.host_inventory_owner_missing')
    return {'reconciled': True, 'unknown_entries': 0}


def capture(state, destination, *, exclude=()):
    """Copy the state root's recovery members; ``exclude`` names FILES or TREES
    entries to withhold (the checkpoint's credential files). A withheld entry
    that exists is listed under ``credentials_excluded``, never as absent."""
    from .native_backup import copy_file
    from .repository_recovery import capture as repositories

    state, destination = Path(state), Path(destination)
    files, links, directories, absent, checkouts, executables = {}, {}, [], [], set(), []
    scratch, excluded = [], []
    total = 0

    def member(source, relative):
        nonlocal total
        metadata = source.lstat()
        if stat.S_ISLNK(metadata.st_mode):
            links[relative] = os.readlink(source)
            return
        if not stat.S_ISREG(metadata.st_mode):
            raise StorageError('storage.host_member_not_regular')
        if len(files) >= MAX_FILES or total + metadata.st_size > MAX_BYTES:
            raise StorageError('storage.host_inventory_limit')
        files[relative] = copy_file(source, destination / relative)
        if metadata.st_mode & stat.S_IXUSR:
            executables.append(relative)
        total += metadata.st_size

    retired = sorted(path.name for path in state.glob('graph.sqlite3.epoch-*-retired*'))
    for name in (*FILES, *TREES, *retired):
        source = state / name
        if name in exclude:
            if source.exists() or source.is_symlink():
                excluded.append(name)
            continue
        if not source.exists() and not source.is_symlink():
            absent.append(name)
            continue
        if source.is_symlink() or not source.is_dir():
            member(source, name)
            continue
        for base, children, names in os.walk(source, followlinks=False):
            base = Path(base)
            if base.is_symlink():
                raise StorageError('storage.host_source_changed')
            relative = base.relative_to(state).as_posix()
            directories.append(relative)
            if len(directories) > MAX_FILES:
                raise StorageError('storage.host_inventory_limit')
            (destination / relative).mkdir(parents=True, exist_ok=True, mode=0o700)
            entries = set(children + names)
            if name == 'runs' and base.parent == source:
                # Prune in place so os.walk never descends into scratch.
                for child in [child for child in children if child in RUN_SCRATCH]:
                    children.remove(child)
                    scratch.append(f'{relative}/{child}')
            if name == 'worktrees' and '.git' in entries:
                checkouts.add(base)
            for child in sorted(entries):
                path = base / child
                if child in names or path.is_symlink():
                    member(path, path.relative_to(state).as_posix())
            if set(os.listdir(base)) != entries:
                raise StorageError('storage.host_source_changed')
    git = repositories(state, destination, checkouts,
        max_files=MAX_FILES - len(files), max_bytes=MAX_BYTES - total)
    for relative, record in git.pop('files').items():
        files[relative] = record
    archives = archive_status(destination, files)
    qualified = not git['unresolved'] and all(item['verified'] for item in archives)
    return {'schema': 'agentos.host-inventory.v1', 'files': files, 'symlinks_not_followed': links,
        'directories': directories, 'absent_optional_paths': absent, 'repositories': git,
        'run_scratch_excluded': scratch, 'credentials_excluded': excluded,
        'owner_executable_files': executables, 'archive_integrity': archives,
        'source_bytes': sum(item['bytes'] for item in files.values()),
        'reconciliation': reconcile(state),
        'capture_complete': True, 'complete': qualified, 'source_root': str(state)}


def archive_status(root, files):
    findings = []
    for name in sorted(files):
        if not name.startswith('archive/') or not name.endswith('/manifest.json'):
            continue
        manifest = json.loads((root / name).read_bytes())
        if 'database_sha256' not in manifest or 'database' not in manifest:
            continue
        database = Path(manifest['database'])
        if database.name != str(database):
            raise StorageError('storage.archive_database_path_invalid')
        recorded = files.get(str(Path(name).parent / database))
        expected = str(manifest['database_sha256']).removeprefix('sha256:')
        observed = recorded['sha256'] if recorded else None
        findings.append({'manifest': name, 'expected_sha256': expected,
            'observed_sha256': observed, 'verified': observed == expected})
    return findings


def verify(root, inventory):
    from .native_backup import file_record

    root = Path(root)
    if inventory.get('schema') != 'agentos.host-inventory.v1':
        raise StorageError('storage.host_inventory_invalid')
    coverage = _verify_reconciliation(inventory)
    for name, reference in inventory['files'].items():
        relative = Path(name)
        path = root / relative
        if (relative.is_absolute() or '..' in relative.parts or relative.as_posix() != name
                or path.resolve() != path.absolute() or not path.is_file()
                or path.stat().st_mode & 0o077 or file_record(path) != reference):
            raise StorageError('storage.host_member_mismatch')
    for name in inventory['directories']:
        relative = Path(name)
        path = root / name
        if (relative.is_absolute() or '..' in relative.parts or not path.is_dir()
                or path.resolve() != path.absolute() or path.stat().st_mode & 0o077):
            raise StorageError('storage.host_directory_invalid')
    for name, target in inventory['symlinks_not_followed'].items():
        if Path(name).is_absolute() or '..' in Path(name).parts or not isinstance(target, str):
            raise StorageError('storage.host_symlink_metadata_invalid')
    if any(name not in inventory['files'] for name in inventory['owner_executable_files']):
        raise StorageError('storage.host_executable_metadata_invalid')
    archives = archive_status(root, inventory['files'])
    qualified = not inventory['repositories']['unresolved'] and all(item['verified'] for item in archives)
    if archives != inventory['archive_integrity'] or qualified != inventory['complete']:
        raise StorageError('storage.host_qualification_mismatch')
    return {**coverage, 'files_verified': len(inventory['files']),
        'retained_epochs_verified': sum(item['verified'] for item in archives),
        'unresolved_archive_integrity': [item for item in archives if not item['verified']],
        'repository_count': len(inventory['repositories']['items']),
        'unresolved_git_dependencies': len(inventory['repositories']['unresolved']),
        'capture_complete': inventory['capture_complete'], 'complete': qualified,
        'symlinks_recreated': False}
