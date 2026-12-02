"""Coordinated recovery checkpoint: seal a workspace export by sha256, fail closed on tamper.

A checkpoint binds one PostgreSQL logical dump, the blob bodies it
references, a host inventory capture and a git bundle per registered
checkout into one directory, sealed by ``manifest.json``. The dump and the
journal head it names must describe the same instant: ``export`` refuses to
write a manifest when the journal moved during the dump, so a checkpoint
never silently names a head that does not match its own dump.

``export`` takes two injectable seams so its composition is provable
without a live PostgreSQL cluster: ``dump_runner`` produces the logical
dump and reports the journal head and schema version it read inside the
dump's own snapshot, and ``bundle_runner`` produces the registered
checkout bundles. Each defaults to the real implementation it replaces
in tests.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from .database import StorageError

SCHEMA = 'agentos.recovery-checkpoint.v1'

# Credential entries a checkpoint never packs (owner ruling 2026-10-12: an
# off-host copy must not carry credentials). host_inventory still names
# them, so a local backup set keeps them; export withholds them and records
# the withheld names in manifest.json under ``credentials_excluded``. Each
# value is the re-seed step a restore prints, with ``{root}`` the restored
# state root. The PostgreSQL DSN files (``admin.dsn``, ``runtime.dsn``) are
# not listed because host_inventory never captured them: restore writes its
# own cluster configuration.
EXCLUDED_CREDENTIALS = {
    # Agent API bearer token. The core supervisor writes it from the
    # AGENTOS_AGENT_TOKEN Fly secret at boot when the file is missing; the
    # enrolled legacy principal keeps the value the source core used.
    'agent-token': (
        'Set the Fly secret AGENTOS_AGENT_TOKEN on the core app to the agent token the '
        'source state root used (the enrolled legacy principal expects that value); the '
        'supervisor writes {root}/agent-token at boot when the file is missing. On a Mac, '
        'write the same token to {root}/agent-token with mode 0600.'),
    # Claude subscription token for the Oracle and the claude adapter.
    'claude-oauth-token': (
        'Run `claude setup-token` on the Mac and write the printed token to '
        '{root}/claude-oauth-token with mode 0600 (on the core: upload it over '
        '`fly ssh sftp` and chown it to agentos).'),
    # Fly API token. The core supervisor rewrites it from the
    # AGENTOS_FLY_API_TOKEN Fly secret at every boot, so nothing is lost.
    'fly-api-token': (
        'Set the Fly secret AGENTOS_FLY_API_TOKEN on the core app; the supervisor writes '
        '{root}/fly-api-token at every boot and replaces a changed value. On a Mac, write '
        'the token to {root}/fly-api-token with mode 0600.'),
    # xAI API key for the grok judge and adapter; the operator places it by hand.
    'grok-api-key': (
        'Write the xAI API key to {root}/grok-api-key with mode 0600.'),
    # Owner-escrowed secret files: the GitHub App private key
    # (AGENTOS_GITHUB_APP_PRIVATE_KEY_PATH points into it) and the
    # review-scorer token.
    'secrets': (
        'Recreate {root}/secrets/ (mode 0700, files 0600) from the owner escrow: the '
        'GitHub App private key named by AGENTOS_GITHUB_APP_PRIVATE_KEY_PATH and '
        'secrets/review-scorer-token.'),
}


def reseed_instructions(manifest, root='<state root>'):
    """One ``{name, instruction}`` row per credential the manifest withheld."""
    names = manifest.get('credentials_excluded') if isinstance(manifest, dict) else None
    rows = []
    for name in sorted(names or ()):
        template = EXCLUDED_CREDENTIALS.get(name,
            'Re-seed {root}/' + name + ' from the operator; it was withheld from the checkpoint.')
        rows.append({'name': name, 'instruction': template.replace('{root}', str(root))})
    return rows


class CheckpointVerificationError(StorageError):
    """Refuses a checkpoint with any missing or digest-mismatched member."""

    def __init__(self, problems):
        self.problems = problems
        summary = '; '.join(f"{item['problem']}:{item['member']}" for item in problems)
        super().__init__(f'storage.checkpoint_verification_failed: {summary}')


def _members(directory):
    directory = Path(directory)
    return sorted(
        path.relative_to(directory).as_posix()
        for path in directory.rglob('*')
        if path.is_file() and path.name != 'manifest.json')


def build_manifest(directory, *, journal_head, deployed_commit, schema_version, exported_at,
                   credentials_excluded=()):
    """Seal every file already present under ``directory`` into manifest.json.

    ``credentials_excluded`` names the credential entries the export withheld,
    so a restore can print their re-seed steps.
    """
    from .native_backup import file_record, write_json

    directory = Path(directory)
    manifest = {
        'schema': SCHEMA,
        'journal_head': journal_head,
        'deployed_commit': deployed_commit,
        'schema_version': schema_version,
        'exported_at': exported_at,
        'credentials_excluded': sorted(credentials_excluded),
        'members': {name: {'sha256': file_record(directory / name)['sha256']}
                    for name in _members(directory)},
    }
    manifest_path = directory / 'manifest.json'
    if manifest_path.exists() or manifest_path.is_symlink():
        manifest_path.unlink()
    write_json(manifest_path, manifest)
    return manifest


def verify(directory):
    """Recompute every member digest; fail closed listing all missing/mismatched members."""
    from .native_backup import file_record

    directory = Path(directory)
    try:
        manifest = json.loads((directory / 'manifest.json').read_text(encoding='utf-8'))
    except (OSError, json.JSONDecodeError) as exc:
        raise StorageError('storage.checkpoint_manifest_unavailable') from exc
    if (manifest.get('schema') != SCHEMA or not isinstance(manifest.get('members'), dict)
            or not manifest['members']):
        raise StorageError('storage.checkpoint_manifest_invalid')

    problems = []
    for name, reference in sorted(manifest['members'].items()):
        relative = Path(name)
        if relative.is_absolute() or '..' in relative.parts or relative.as_posix() != name:
            raise StorageError('storage.checkpoint_manifest_path_invalid')
        path = directory / relative
        if path.is_symlink() or not path.is_file():
            problems.append({'member': name, 'problem': 'missing'})
            continue
        observed = file_record(path)['sha256']
        if observed != (reference or {}).get('sha256'):
            problems.append({'member': name, 'problem': 'mismatch',
                              'expected': (reference or {}).get('sha256'), 'observed': observed})
    if problems:
        raise CheckpointVerificationError(problems)
    return manifest


def _run_dump(config, destination):
    """Produce the logical dump with native_backup's own dump commands."""
    import psycopg
    from .native_backup import database_command
    from .runtime import private_text

    dsn = private_text(Path(config['backup_dsn_file'])).strip()
    binaries = Path(config['postgres_bin'])
    with psycopg.connect(dsn, autocommit=True) as conn:
        with conn.transaction():
            conn.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY')
            snapshot = conn.execute('SELECT pg_export_snapshot()').fetchone()[0]
            # The head and schema version are read inside the exported
            # snapshot, so they name exactly the state pg_dump serializes
            # even while pollers and the Brain keep appending to the journal.
            head = conn.execute(
                'SELECT position,hash FROM agentos.journal_heads WHERE workspace_id=%s',
                (config['workspace'],)).fetchone()
            if head is None:
                raise StorageError('storage.checkpoint_workspace_unavailable')
            schema_version = conn.execute(
                'SELECT max(version) FROM agentos.schema_versions').fetchone()[0]
            database_command(binaries / 'pg_dumpall', dsn,
                ['--roles-only', '--file', destination / 'roles.sql'])
            database_command(binaries / 'pg_dump', dsn,
                ['--format=custom', '--snapshot', snapshot, '--file', destination / 'database.dump'])
    return {'schema_version': str(schema_version), 'journal_head': f'{head[0]}:{head[1]}'}


def _capture_bundles(state_root, destination):
    """Bundle every registered checkout with repository_recovery's own layout."""
    from .repository_recovery import capture as capture_repositories

    return capture_repositories(Path(state_root), Path(destination), set())


def export(state_root, destination, *, dump_runner=None, bundle_runner=None):
    """Compose a coordinated recovery checkpoint from the existing capture paths.

    Calls ``dump_runner`` for the logical dump, which reports the journal
    head and schema version it read inside the dump's own snapshot so one
    checkpoint names exactly the head its dump contains, ``bundle_runner``
    for the registered checkout bundles (recorded in repositories.json),
    and host_inventory's capture (itself bundling any checkout it
    separately discovers, and withholding EXCLUDED_CREDENTIALS) and copies
    referenced blob bodies by digest, then seals the result with
    build_manifest, which records the withheld credential names. Raises instead of writing
    manifest.json when the dump runner reports no journal head.
    """
    from agentos.ids import utc_now
    from .blobs import BlobStore
    from .host_inventory import capture as capture_host
    from .native_backup import copy_file, write_json
    from .runtime import read_config, selected_config

    dump_runner = dump_runner or _run_dump
    bundle_runner = bundle_runner or _capture_bundles

    state_root = Path(state_root).resolve()
    destination = Path(destination).resolve()
    selected = selected_config(state_root)
    if selected is None:
        raise StorageError('storage.checkpoint_config_required')
    config = read_config(selected)
    if 'backup_dsn_file' not in config or 'postgres_bin' not in config:
        raise StorageError('storage.checkpoint_config_required')

    destination.mkdir(parents=True, mode=0o700)

    dump = dump_runner(config, destination)
    journal_head = dump.get('journal_head') if isinstance(dump, dict) else None
    if not isinstance(journal_head, str) or not journal_head:
        raise StorageError('storage.checkpoint_journal_head_unbound')
    schema_version = dump['schema_version']

    blobs_root = Path(config['blobs_dir']).resolve()
    blobs = BlobStore(blobs_root)
    (destination / 'blobs').mkdir(mode=0o700)
    for path in sorted(blobs.root.iterdir()):
        if path.name.startswith('.staged-'):
            continue
        blobs.path(path.name)
        record = copy_file(path, destination / 'blobs' / path.name)
        if record['sha256'] != path.name:
            raise StorageError('storage.checkpoint_blob_digest_mismatch')

    host_inventory = capture_host(state_root, destination / 'host', exclude=EXCLUDED_CREDENTIALS)
    write_json(destination / 'host-inventory.json', host_inventory)

    repositories = bundle_runner(state_root, destination)
    write_json(destination / 'repositories.json', repositories)

    try:
        deploy_state = json.loads((state_root / 'continuous-deploy.json').read_text(encoding='utf-8'))
    except (OSError, json.JSONDecodeError) as exc:
        raise StorageError('storage.checkpoint_deploy_state_unavailable') from exc
    deployed_commit = deploy_state.get('deployed_commit')
    if not isinstance(deployed_commit, str) or not re.fullmatch(r'[0-9a-f]{40}', deployed_commit):
        raise StorageError('storage.checkpoint_deploy_state_invalid')

    return build_manifest(destination, journal_head=journal_head,
        deployed_commit=deployed_commit, schema_version=schema_version,
        exported_at=utc_now(), credentials_excluded=host_inventory['credentials_excluded'])
