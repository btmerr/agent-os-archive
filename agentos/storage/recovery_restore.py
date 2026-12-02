"""Local checkpoint restoration and explicit activation; never start workers.

The sealed source stays private and immutable input. postgres.json is the
local selection point and is published only under the journal writer locks.
No source DSN or source executable path is used, including during activation.
"""

from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import stat
import tempfile
from uuid import UUID, uuid4

from .database import StorageError
from .disposable_cluster import disposable_postgres
from .native_backup import copy_file, database_command, digest_memo, file_record, write_json, sync_directories
from .recovery_checkpoint import reseed_instructions, verify as verify_checkpoint

MARKER = 'restored.json'
RECEIPT = 'restore-verification.json'


def _json(path):
    return json.loads(Path(path).read_bytes())


def _relative(name):
    path = Path(name)
    if not name or path.is_absolute() or '..' in path.parts or path.as_posix() != name or name == '.':
        raise StorageError('storage.restore_path_invalid')
    return path


def _sibling_links(links, captured, *, code):
    """The recorded links a restore may recreate, else refuse the checkpoint.

    Only a bare sibling target that was itself captured qualifies (every
    agent-os-v1 checkout tracks CLAUDE.md -> AGENTS.md). An absolute target,
    one with a separator or '..', or one outside the captured set stays
    refused, so a restored link can never point outside its own tree.
    """
    allowed = {}
    for name, target in links.items():
        path = _relative(name)
        if (not isinstance(target, str) or target in ('', '.', '..') or '/' in target or '\\' in target
                or (path.parent / target).as_posix() not in captured):
            raise StorageError(code)
        allowed[name] = target
    return allowed


def _canonical(path):
    path = Path(os.path.abspath(path))
    if path.resolve() != path:
        raise StorageError('storage.restore_symlink_path')
    return path


def _tree(root, links=None):
    """Refuse any non-regular member; ``links`` names the only links allowed.

    A checkpoint has no links. A restored root may hold exactly the sibling
    links its own restore recorded, each still pointing at a regular file.
    """
    allowed = links or {}
    for path in root.rglob('*'):
        if path.is_symlink():
            target = allowed.get(path.relative_to(root).as_posix())
            sibling = path.parent / str(target)
            if (target is None or os.readlink(path) != target or '/' in target or target in ('.', '..')
                    or sibling.is_symlink() or not sibling.is_file()):
                raise StorageError('storage.restore_unsafe_member')
            continue
        socket = path.parent == root / 'cluster' and stat.S_ISSOCK(path.lstat().st_mode)
        if not (path.is_file() or path.is_dir() or socket):
            raise StorageError('storage.restore_unsafe_member')


def _repositories(root, metadata, members):
    if metadata['unresolved']:
        raise StorageError('storage.restore_repository_unresolved')
    for item in metadata['items']:
        directory = item['directory']
        if not re.fullmatch(r'repository-recovery/[0-9]+', directory):
            raise StorageError('storage.repository_manifest_invalid')
        if _json(root / directory / 'checkout.json') != item:
            raise StorageError('storage.repository_manifest_invalid')
        required = {f'{directory}/{name}' for name in ('repository.bundle', 'staged.patch', 'checkout.json')}
        for name in (*item['working_files'], *item['deleted_working_paths'],
                     *item['owner_executable_files'], *item['symlinks_not_followed']):
            if '.git' in _relative(name).parts:
                raise StorageError('storage.restore_repository_path_invalid')
        _sibling_links(item['symlinks_not_followed'], set(item['working_files']),
                       code='storage.restore_repository_symlinks_unsupported')
        required.update(f'{directory}/working/{name}' for name in item['working_files'])
        if not required <= members:
            raise StorageError('storage.restore_repository_member_missing')
        if not set(item['owner_executable_files']) <= set(item['working_files']):
            raise StorageError('storage.repository_manifest_invalid')
        if (not Path(item['root']).is_absolute() or '..' in Path(item['root']).parts
                or not re.fullmatch(r'[a-f0-9]{40}|[a-f0-9]{64}', item['head'])):
            raise StorageError('storage.repository_manifest_invalid')


def _members(root, manifest):
    # Export omits files named manifest.json from its flat member list.
    # Nested archive/repository manifests are still transitively sealed by
    # inventory/repositories.json's file records. Verify those records too.
    members = set(manifest['members'])
    inventory = _json(root / 'host-inventory.json')
    records = {'host/' + name: record for name, record in inventory['files'].items()}
    records.update(_json(root / 'repositories.json').get('files', {}))
    for name, record in records.items():
        path = root / _relative(name)
        if file_record(path) != record:
            raise StorageError('storage.restore_inventory_member_mismatch')
        members.add(name)
    return members


def _validate(root):
    # Manifest absence retains checkpoint.verify's documented refusal code.
    if not (root / 'manifest.json').exists():
        return verify_checkpoint(root)
    _canonical(root)
    _tree(root)
    manifest = verify_checkpoint(root)
    members = set(manifest['members'])
    if not {'database.dump', 'roles.sql', 'host-inventory.json', 'repositories.json'} <= members:
        raise StorageError('storage.restore_required_member_missing')
    members = _members(root, manifest)
    if (not re.fullmatch(r'[0-9]+:[a-f0-9]{64}', str(manifest.get('journal_head')))
            or not re.fullmatch(r'[a-f0-9]{40}', str(manifest.get('deployed_commit')))
            or not str(manifest.get('schema_version', '')).isdigit()):
        raise StorageError('storage.restore_checkpoint_metadata_invalid')
    for name in members:
        _relative(name)
    if any(not (root / name).stat().st_size for name in ('database.dump', 'roles.sql')):
        raise StorageError('storage.restore_dump_empty')
    inventory = _json(root / 'host-inventory.json')
    from .host_inventory import FILES, TREES
    for name in (*inventory['files'], *inventory['directories']):
        first = _relative(name).parts[0]
        if first not in (*FILES, *TREES, 'repository-recovery') and not re.fullmatch(r'graph.sqlite3.epoch-.*-retired.*', first):
            raise StorageError('storage.restore_inventory_path_invalid')
    if not Path(inventory['source_root']).is_absolute() or '..' in Path(inventory['source_root']).parts:
        raise StorageError('storage.restore_inventory_invalid')
    if {'host/' + name for name in inventory['files']} != {name for name in members if name.startswith('host/')}:
        raise StorageError('storage.restore_inventory_member_missing')
    from .host_inventory import verify as verify_host
    # Reconciliation also describes *uncaptured* owner escrow/unknown entries.
    # Those are reported in the receipt, not invented as restored members.
    coverage = verify_host(root / 'host', {k: v for k, v in inventory.items() if k != 'reconciliation'})
    if not coverage['complete'] or not coverage['capture_complete']:
        raise StorageError('storage.restore_inventory_incomplete')
    _sibling_links(inventory['symlinks_not_followed'], set(inventory['files']),
                   code='storage.restore_inventory_incomplete')
    _repositories(root, _json(root / 'repositories.json'), members)
    _repositories(root / 'host', inventory['repositories'],
                  {name.removeprefix('host/') for name in members if name.startswith('host/')})
    for name in members:
        if name.startswith('blobs/') and Path(name).name != file_record(root / name)['sha256']:
            raise StorageError('storage.checkpoint_blob_digest_mismatch')
    return manifest


def _copy_verified(source, destination, manifest):
    destination.mkdir(mode=0o700)
    for name in ('manifest.json', *_members(source, manifest)):
        copy_file(source / name, destination / name)
    inventory = _json(destination / 'host-inventory.json')
    for name in inventory['directories']:
        (destination / 'host' / _relative(name)).mkdir(parents=True, exist_ok=True, mode=0o700)
    if _validate(destination) != manifest:
        raise StorageError('storage.backup_source_changed')


def _rebase(value, mappings, target):
    if isinstance(value, dict):
        return {_rebase(key, mappings, target): _rebase(child, mappings, target) for key, child in value.items()}
    if isinstance(value, list):
        return [_rebase(child, mappings, target) for child in value]
    if isinstance(value, str) and value.startswith('/'):
        path = Path(os.path.normpath(value))
        for old, new in mappings:
            if path.is_relative_to(old):
                return str(new / path.relative_to(old))
        return str(target / 'external' / hashlib.sha256(value.encode()).hexdigest() / path.name)
    return value


def _restore_repositories(source, target, metadata):
    from .repository_recovery import git, verify
    verify(source, {'repositories': metadata})
    mappings = []
    for index, item in enumerate(metadata['items']):
        captured = source / item['directory']
        checkout = target / str(index)
        target.mkdir(parents=True, exist_ok=True, mode=0o700)
        git(target, ['clone', '--no-checkout', '--no-local', str(captured / 'repository.bundle'), str(checkout)])
        git(checkout, ['update-ref', '--no-deref', 'HEAD', item['head']])
        git(checkout, ['fetch', '--no-tags', str(captured / 'repository.bundle'), '+refs/*:refs/*'])
        git(checkout, ['read-tree', item['head']])
        if (captured / 'staged.patch').stat().st_size:
            git(checkout, ['apply', '--cached', '--binary', str(captured / 'staged.patch')])
        for name in item['working_files']:
            path = checkout / name
            if path.exists() or path.is_symlink():
                path.unlink()
            copy_file(captured / 'working' / name, path)
            path.chmod(0o700 if name in item['owner_executable_files'] else 0o600)
        for name in item['deleted_working_paths']:
            (checkout / name).unlink(missing_ok=True)
        for name, link in _sibling_links(item['symlinks_not_followed'], set(item['working_files']),
                                         code='storage.restore_repository_symlinks_unsupported').items():
            path = checkout / name
            if path.exists() or path.is_symlink():
                path.unlink()
            path.symlink_to(link)
        git(checkout, ['config', '--remove-section', 'remote.origin'])
        git(checkout, ['fsck', '--full', '--no-reflogs'])
        checkout.chmod(0o700)
        for path in checkout.rglob('*'):
            if path.is_symlink():
                continue
            path.chmod(0o700 if path.is_dir() or path.stat().st_mode & 0o100 else 0o600)
        mappings.append((Path(item['root']), checkout))
    return mappings


def _files(source, target):
    inventory = _json(source / 'host-inventory.json')
    mappings = _restore_repositories(source, target / 'repositories', _json(source / 'repositories.json'))
    mappings += _restore_repositories(source / 'host', target / 'host-repositories', inventory['repositories'])
    mappings.append((Path(inventory['source_root']), target))
    mappings.sort(key=lambda pair: len(str(pair[0])), reverse=True)
    for name in inventory['directories']:
        (target / _relative(name)).mkdir(parents=True, exist_ok=True, mode=0o700)
    for name in inventory['files']:
        if name.startswith('repository-recovery/'):
            continue
        destination = target / _relative(name)
        # Captured .git pointers must never reconnect a restored worktree to
        # the source Git directory. Bundles above own repository restoration.
        if '.git' in destination.relative_to(target).parts:
            continue
        copy_file(source / 'host' / name, destination)
        if name.endswith('.json'):
            value = _rebase(_json(destination), mappings, target)
            destination.write_text(json.dumps(value, sort_keys=True))
        destination.chmod(0o700 if name in inventory['owner_executable_files'] else 0o600)
    for name, link in _sibling_links(inventory['symlinks_not_followed'], set(inventory['files']),
                                     code='storage.restore_inventory_incomplete').items():
        if name.startswith('repository-recovery/') or '.git' in _relative(name).parts:
            continue
        (target / _relative(name)).symlink_to(link)
    (target / 'blobs').mkdir(mode=0o700)
    for path in (source / 'blobs').glob('*'):
        copy_file(path, target / 'blobs' / path.name)
    return {'repositories': len(mappings) - 1,
            'reconciliation': inventory.get('reconciliation'),
            'path_mappings': [[str(a), str(b)] for a, b in mappings]}


def _connect(dsn):
    import psycopg
    # Explicit DSN fields override any PGSERVICE defaults; passing service=''
    # makes libpq look up a service literally named "" and fail
    # ("definition of service \"\" not found", restore proof 2026-09-30).
    return psycopg.connect(dsn, autocommit=True, hostaddr='', options='',
                           passfile='/dev/null', connect_timeout=5)


def _local_connection(conn, root):
    if (conn.info.server_version // 10000 != 18
            or Path(conn.execute('SHOW data_directory').fetchone()[0]) != root / 'cluster' / 'data'
            or conn.execute('SHOW listen_addresses').fetchone()[0] != ''):
        raise StorageError('storage.restore_cluster_identity_mismatch')


def _heads(conn):
    rows = conn.execute('SELECT workspace_id,position,hash FROM agentos.journal_heads ORDER BY workspace_id').fetchall()
    return {str(workspace): f'{position}:{digest}' for workspace, position, digest in rows}


def _identity(conn, manifest):
    if str(conn.execute('SELECT max(version) FROM agentos.schema_versions').fetchone()[0]) != manifest['schema_version']:
        raise StorageError('storage.schema_version_mismatch')
    heads = _heads(conn)
    matching = [workspace for workspace, head in heads.items() if head == manifest['journal_head']]
    if len(matching) != 1:
        raise StorageError('storage.restore_journal_head_mismatch')
    workspace = matching[0]
    row = conn.execute("SELECT m.principal_id,m.project_id,h.id FROM agentos.memberships m "
        "JOIN agentos.principals p ON p.workspace_id=m.workspace_id AND p.id=m.principal_id "
        "JOIN agentos.hosts h ON h.workspace_id=m.workspace_id "
        "WHERE m.workspace_id=%s AND m.role='owner' AND NOT p.revoked "
        "ORDER BY m.principal_id,m.project_id,h.id LIMIT 1", (workspace,)).fetchone()
    roles = conn.execute("SELECT rolname FROM pg_roles WHERE NOT rolsuper AND NOT rolbypassrls AND rolcanlogin "
        "AND has_schema_privilege(oid,'agentos','USAGE') ORDER BY rolname").fetchall()
    if row is None or len(roles) != 1:
        raise StorageError('storage.restore_runtime_identity_ambiguous')
    return dict(workspace=workspace, principal=str(row[0]), project=str(row[1]), host=str(row[2]), runtime_role=roles[0][0])


def _projections(conn, workspace, *, rebuild, require_active):
    from . import projections
    with conn.transaction(force_rollback=not rebuild):
        conn.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ')
        generation = projections.start(conn, workspace)
        while projections.catch_up(conn, workspace, generation)['applied']:
            pass
        if require_active:
            active = conn.execute("SELECT position,hash,version,error FROM agentos.projection_generations "
                "WHERE workspace_id=%s AND state='active'", (workspace,)).fetchall()
            candidate = conn.execute('SELECT position,hash,version,error FROM agentos.projection_generations '
                'WHERE workspace_id=%s AND id=%s', (workspace, generation)).fetchall()
            different = conn.execute("WITH actual AS (SELECT v.mission_id,v.project_id,v.body,v.source_position "
                "FROM agentos.mission_views v JOIN agentos.projection_generations g "
                "ON g.workspace_id=v.workspace_id AND g.id=v.generation_id "
                "WHERE v.workspace_id=%s AND g.state='active'), expected AS ("
                "SELECT mission_id,project_id,body,source_position FROM agentos.mission_views "
                "WHERE workspace_id=%s AND generation_id=%s) "
                "SELECT 1 FROM ((SELECT * FROM actual EXCEPT SELECT * FROM expected) UNION ALL "
                "(SELECT * FROM expected EXCEPT SELECT * FROM actual)) difference LIMIT 1",
                (workspace, workspace, generation)).fetchone()
            if active != candidate or different:
                raise StorageError('storage.restore_projection_mismatch')
        projections.activate(conn, workspace, generation, dry_run=not rebuild)


def _verify(conn, root, config, *, fence=False, revalidate=False):
    from .native_restore import verify_recovery, expected_versions, _runtime_read
    from .governance_recovery import verify as verify_governance
    from .governance_restore import fence_restored
    from .blobs import BlobStore
    from psycopg.conninfo import make_conninfo

    if conn.execute('SELECT version,digest FROM agentos.schema_versions ORDER BY version').fetchall() != expected_versions():
        raise StorageError('storage.schema_version_mismatch')
    governance = verify_governance(conn)
    if fence and governance is not None:
        fence_restored(conn)
        governance = verify_governance(conn)
    blobs = BlobStore(root / 'blobs')
    reports = {}
    for workspace in _heads(conn):
        workspace = UUID(workspace)
        report = verify_recovery(conn, workspace, blobs)
        if not report['healthy']:
            raise StorageError('storage.restore_history_mismatch')
        _projections(conn, workspace, rebuild=fence, require_active=revalidate)
        reports[str(workspace)] = report
    runtime_config = {**config, **{key: UUID(config[key]) for key in ('workspace', 'principal', 'project', 'host')}}
    runtime_read = _runtime_read(make_conninfo(conn.info.dsn, user=config['runtime_role']), runtime_config,
                                fenced=bool(governance and governance['recovery_required']))
    counts = {table: conn.execute('SELECT count(*) FROM agentos.' + table).fetchone()[0]
              for table in ('graph_nodes', 'graph_edges', 'journal', 'missions')}
    # Effects in flight or unresolved at the checkpoint: reconcile, never replay (roadmap E24).
    uncertain = {row[0]: row[1] for row in conn.execute(
        "SELECT state,count(*) FROM agentos.effects WHERE state IN ('claimed','ambiguous') "
        "GROUP BY state ORDER BY state").fetchall()}
    return dict(ok=True, heads=_heads(conn), counts=counts, recovery=reports,
                projections_verified=True, governance=governance, runtime_read=runtime_read,
                uncertain_effects=uncertain)


def _binaries(selected=None):
    location = selected or os.environ.get('AGENTOS_POSTGRES_BIN')
    if location is None:
        found = shutil.which('pg_ctl')
        location = str(Path(found).parent) if found else None
    if location is None:
        location = next((path for path in ('/opt/homebrew/opt/postgresql@18/bin',
            '/usr/local/opt/postgresql@18/bin', '/usr/lib/postgresql/18/bin')
            if (Path(path) / 'pg_ctl').is_file()), None)
    if location is None or not Path(location).is_absolute():
        raise StorageError('storage.restore_binaries_required')
    return Path(location).resolve()


def _atomic(root, name, value):
    temporary = root / ('.' + name + '-' + uuid4().hex)
    write_json(temporary, value)
    os.replace(temporary, root / name)
    descriptor = os.open(root, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _target_identity(root):
    info = root.stat()
    return dict(path=str(root), device=info.st_dev, inode=info.st_ino)


def _configuration(root, dsn, identity, binaries):
    from psycopg.conninfo import make_conninfo
    for name, value in [('admin.dsn', dsn), ('runtime.dsn', make_conninfo(dsn, user=identity['runtime_role']))]:
        path = root / name
        path.write_text(value)
        path.chmod(0o600)
    return dict(version=1, **identity, postgres_bin=str(binaries),
                dsn_file=str(root / 'runtime.dsn'), backup_dsn_file=str(root / 'admin.dsn'),
                blobs_dir=str(root / 'blobs'), data_dir=str(root / 'cluster' / 'data'))


def _report(value):
    return json.loads(json.dumps(value, default=str))


def _file_seal(root):
    # Cluster pages change on startup; PostgreSQL recovery checks seal them.
    return {str(path.relative_to(root)): file_record(path) for path in sorted(root.rglob('*'))
            if path.is_file() and not path.is_symlink() and path.relative_to(root).parts[0] not in
            ('cluster', 'checkpoint', MARKER, RECEIPT, '.recovery.lock', 'postgres.json')}


def _link_seal(root):
    """Every link restore created, by root-relative name, with its exact target."""
    return {path.relative_to(root).as_posix(): os.readlink(path) for path in sorted(root.rglob('*'))
            if path.is_symlink() and path.relative_to(root).parts[0] not in ('cluster', 'checkpoint')}


def preflight(checkpoint):
    """Run every check restore runs on a checkpoint before it writes anything; return its manifest."""
    with digest_memo():
        return _validate(Path(checkpoint))


def restore(checkpoint, into, *, binaries=None, cluster=None, dump=None, connect=None,
            verify=None, identify=None, configure=None):
    # The checkpoint and its private copy are each hashed once, not once per check.
    with digest_memo():
        return _restore(checkpoint, into, binaries=binaries, cluster=cluster, dump=dump, connect=connect,
                        verify=verify, identify=identify, configure=configure)


def _restore(checkpoint, into, *, binaries, cluster, dump, connect, verify, identify, configure):
    source = Path(checkpoint)
    original = _validate(source)
    source, target = _canonical(source), _canonical(into)
    if source.is_relative_to(target) or target.is_relative_to(source):
        raise StorageError('storage.restore_overlapping_paths')
    if target.exists() and (not target.is_dir() or any(target.iterdir())):
        raise StorageError('storage.restore_target_occupied')
    binaries = _binaries(binaries)
    with tempfile.TemporaryDirectory(prefix='aos-verified-') as temporary:
        copied = Path(temporary).resolve() / 'checkpoint'
        _copy_verified(source, copied, original)
        from .repository_recovery import verify as verify_repositories
        verify_repositories(copied, {'repositories': _json(copied / 'repositories.json')})
        verify_repositories(copied / 'host', _json(copied / 'host-inventory.json'))
        # Recheck after copying, before reserving the target. mkdir is exclusive.
        if target.exists():
            target.rmdir()
        target.mkdir(mode=0o700, parents=True)
        checkpoint_root = target / 'checkpoint'
        shutil.move(str(copied), checkpoint_root)
        files = _files(checkpoint_root, target)
        username = 'aos_restore_' + uuid4().hex
        with (cluster or disposable_postgres)(binaries, root=target / 'cluster', username=username) as dsn:
            runner = dump or database_command
            runner(binaries / 'psql', dsn, ['--no-psqlrc', '--set', 'ON_ERROR_STOP=1', '--file', checkpoint_root / 'roles.sql'])
            runner(binaries / 'pg_restore', dsn, ['--exit-on-error', '--single-transaction', checkpoint_root / 'database.dump'])
            with (connect or _connect)(dsn) as conn:
                _local_connection(conn, target)
                identity = (identify or _identity)(conn, original)
                config = (configure or _configuration)(target, dsn, identity, binaries)
                before = _report((verify or _verify)(conn, target, config))
                if original['journal_head'] != before['heads'][config['workspace']]:
                    raise StorageError('storage.restore_journal_head_mismatch')
                report = _report((verify or _verify)(conn, target, config, fence=True))
                if not before['ok'] or not report['ok']:
                    raise StorageError('storage.restore_verification_failed')
        write_json(target / 'postgres.inactive.json', config)
        receipt = dict(schema='agentos.restore-verification.v1', target=_target_identity(target),
                       checkpoint_sha256=file_record(checkpoint_root / 'manifest.json')['sha256'],
                       username=username, files=files, verification=report, checkpoint_head=original['journal_head'],
                       before_fencing=before, local_files=_file_seal(target), local_links=_link_seal(target))
        write_json(target / RECEIPT, receipt)
        sync_directories(target)
        _atomic(target, MARKER, dict(schema='agentos.restored.v1', status='inactive', target=receipt['target'],
                                    checkpoint_sha256=receipt['checkpoint_sha256'], receipt_sha256=file_record(target / RECEIPT)['sha256']))
    # The checkpoint withheld these credential files; the restored root
    # starts without them and the operator re-seeds each one.
    return dict(ok=True, state_root=str(target), active=False,
                credentials_to_reseed=reseed_instructions(original, target),
                activation_command=shlex.join(['python3', '-m', 'agentos', 'recover', 'activate',
                                               '--state-root', str(target), '--i-am-the-only-writer']))


@contextmanager
def _operation_lock(root):
    descriptor = os.open(root / '.recovery.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise StorageError('storage.restore_competing_writer') from None
        yield
    finally:
        os.close(descriptor)


def _bound_receipt(root):
    if (root / 'postgres.json').exists():
        raise StorageError('storage.restore_already_active')
    if (root / MARKER).is_symlink() or (root / RECEIPT).is_symlink():
        raise StorageError('storage.restore_unsafe_member')
    receipt = _json(root / RECEIPT)
    links = receipt.get('local_links') or {}
    _tree(root, links)
    marker = _json(root / MARKER)
    manifest = _validate(root / 'checkpoint')
    if (root.stat().st_mode & 0o077
            or any((root / _relative(name)).stat().st_mode & 0o077 for name in receipt['local_files'])
            or marker['schema'] != 'agentos.restored.v1' or marker['status'] != 'inactive'
            or receipt['schema'] != 'agentos.restore-verification.v1'
            or marker['target'] != _target_identity(root) or receipt['target'] != marker['target']
            or marker['receipt_sha256'] != file_record(root / RECEIPT)['sha256']
            or marker['checkpoint_sha256'] != receipt['checkpoint_sha256']
            or receipt['checkpoint_sha256'] != file_record(root / 'checkpoint' / 'manifest.json')['sha256']
            or receipt['checkpoint_head'] != manifest['journal_head']
            or receipt['local_files'] != _file_seal(root) or links != _link_seal(root)
            or not receipt['verification']['ok']):
        raise StorageError('storage.restore_receipt_mismatch')
    return receipt, _json(root / 'postgres.inactive.json')


def _writer_locks(conn):
    conn.execute("SET LOCAL lock_timeout='1s'")
    try:
        conn.execute('SELECT workspace_id FROM agentos.journal_heads ORDER BY workspace_id FOR UPDATE NOWAIT').fetchall()
    except Exception as exc:
        if getattr(exc, 'sqlstate', None) in ('55P03', '57014'):
            raise StorageError('storage.restore_competing_writer') from None
        raise


def activate(state_root, *, i_am_the_only_writer=False, cluster=None, connect=None, verify=None):
    root = _canonical(state_root)
    with _operation_lock(root), digest_memo():
        receipt, config = _bound_receipt(root)
        # There is no hosted workspace writer fence in this repository. The
        # declaration covers the source host, never substitutes for local locks.
        if not i_am_the_only_writer:
            raise StorageError('storage.restore_sole_writer_required')
        with (cluster or disposable_postgres)(Path(config['postgres_bin']), root=root / 'cluster',
                username=receipt['username'], resume=True) as dsn:
            with (connect or _connect)(dsn) as conn:
                _local_connection(conn, root)
                with conn.transaction():
                    conn.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ')
                    _writer_locks(conn)
                    report = _report((verify or _verify)(conn, root, config, revalidate=True))
                    if not report['ok'] or report != receipt['verification']:
                        raise StorageError('storage.restore_revalidation_failed')
                    # The local selection and declaration are one atomic file.
                    _atomic(root, 'postgres.json', {**config, 'recovery_activation': {
                        'receipt_sha256': file_record(root / RECEIPT)['sha256'],
                        'i_am_the_only_writer': True, 'target': receipt['target']}})
    return dict(ok=True, active=True, state_root=str(root), workers_started=False)


def add_cli(subparsers):
    recover = subparsers.add_parser('recover', help='restore and explicitly activate a local checkpoint')
    actions = recover.add_subparsers(dest='recover_command', required=True)
    effects = actions.add_parser('effects', help='list uncertain effects and settle only read-only observations')
    effects.add_argument('--state-root', type=Path, required=True)
    effects.add_argument('--settle', action='store_true')
    restore_parser = actions.add_parser('restore', help='create a verified inactive local state root')
    restore_parser.add_argument('--checkpoint', type=Path, required=True)
    restore_parser.add_argument('--into', type=Path, required=True)
    restore_parser.add_argument('--postgres-bin', type=Path, help='PostgreSQL 18 binaries (or AGENTOS_POSTGRES_BIN/PATH)')
    activation = actions.add_parser('activate', help='select verified restored state after writer checks')
    activation.add_argument('--state-root', type=Path, required=True)
    activation.add_argument('--i-am-the-only-writer', action='store_true')
    drill = actions.add_parser('drill', help='restore into a new root and measure recovery objectives')
    drill.add_argument('--checkpoint', type=Path, required=True)
    drill.add_argument('--into', type=Path, required=True)
    drill.add_argument('--source-state-root', type=Path, required=True,
                       help='source root for device comparison and append-only drill history')
    drill.add_argument('--rpo-hours', type=float, required=True, help='newest acceptable checkpoint age')
    drill.add_argument('--rto-minutes', type=float, required=True, help='longest acceptable restore time')
    drill.add_argument('--postgres-bin', type=Path)
    handover = actions.add_parser('handover', help='fence this old primary after its final checkpoint')
    handover.add_argument('--state-root', type=Path, required=True)
    handover.add_argument('--to', required=True, help='https URL of the new primary')
    handover.add_argument('--journal-head', type=int, required=True)


def cli(args):
    try:
        if args.recover_command == 'effects':
            from agentos.recovery_effects import recover
            result = recover(args.state_root, settle=args.settle)
        elif args.recover_command == 'handover':
            from .runtime import write_handover
            result = dict(ok=True, handover=write_handover(
                args.state_root, to=args.to, journal_head=args.journal_head,
                now=datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z')))
        elif args.recover_command == 'restore':
            result = restore(args.checkpoint, args.into, binaries=args.postgres_bin)
        elif args.recover_command == 'drill':
            from agentos.recovery_drill import drill
            result = drill(args.checkpoint, args.into, rpo_hours=args.rpo_hours, rto_minutes=args.rto_minutes,
                           source_state_root=args.source_state_root,
                           restore_fn=lambda checkpoint, into: restore(checkpoint, into, binaries=args.postgres_bin))
        else:
            result = activate(args.state_root, i_am_the_only_writer=args.i_am_the_only_writer)
    except (StorageError, OSError, ValueError, KeyError, TypeError) as exc:
        result = dict(ok=False, error=str(exc) if isinstance(exc, StorageError) else 'storage.restore_input_invalid')
    except Exception:
        # Client errors must not expose restored roles, SQL, or credential bytes.
        result = dict(ok=False, error='storage.restore_database_failed')
    print(json.dumps(result, indent=2, default=str))
    return 0 if result['ok'] else 1
