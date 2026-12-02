"""Disposable dirty repositories, retained epochs, and private host files."""

from contextlib import closing
import sqlite3

from agentos.graph import _DDL
from agentos.storage.native_backup import file_record, write_json
from agentos.storage.repository_recovery import git
from agentos.repositories import RepositoryRegistry


def populate(root, state, private):
    archive = state / 'archive/epoch-001'
    archive.mkdir(parents=True, mode=0o700)
    # Host capture checks a retained archive by its manifest digest only, so
    # an empty graph schema is enough; no writable graph is opened.
    with closing(sqlite3.connect(archive / 'graph-001.sqlite3')) as database, database:
        database.executescript(_DDL)
    (archive / 'graph-001.sqlite3').chmod(0o600)
    write_json(archive / 'manifest.json', {'epoch': 1, 'database': 'graph-001.sqlite3',
        'database_sha256': 'sha256:' + file_record(archive / 'graph-001.sqlite3')['sha256']})
    private(state / 'graph.sqlite3.epoch-001-retired', 'retired source also retained')
    private(state / 'secrets/private-fixture', 'secret fixture never printed')
    private(state / 'planning-streams/project/principal/current.jsonl', 'unfinished native transcript')
    repository = root / 'repository'
    repository.mkdir(mode=0o700)
    git(repository, ['init', '--initial-branch=main'])
    private(repository / 'tracked.txt', 'committed\n')
    private(repository / '.gitignore', 'ignored.txt\n')
    git(repository, ['add', '.'])
    git(repository, ['-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid',
                     '-c', 'commit.gpgsign=false', 'commit', '-m', 'fixture baseline'])
    private(repository / 'tracked.txt', 'staged\n')
    git(repository, ['add', 'tracked.txt'])
    private(repository / 'tracked.txt', 'unstaged\n')
    private(repository / 'untracked.txt', 'untracked content')
    private(repository / 'ignored.txt', 'ignored content also retained')
    (repository / 'outside-link').symlink_to(root / 'outside')
    worktree = state / 'worktrees/repository/topic'
    worktree.parent.mkdir(parents=True, mode=0o700)
    git(repository, ['worktree', 'add', '-b', 'topic', str(worktree)])
    private(worktree / 'untracked-topic.txt', 'worktree uncommitted content')
    RepositoryRegistry(state)._save({'github.com/fixture/repository': {'source': 'github', 'status': 'linked',
        'slug': 'fixture/repository', 'root': str(repository)}})
    return repository


def closed_graph(admin, dsn, target, label, build=None):
    """Write ``target`` as a closed legacy graph and return ``build``'s result.

    The writable SQLite graph is retired. A closed source is therefore a
    read-only report snapshot of a disposable native workspace: ``build``
    adds its nodes there, and ``export_snapshot`` writes them to ``target``.
    """
    from psycopg.conninfo import make_conninfo
    from agentos.storage.database import Database
    from agentos.storage.project_graph import ProjectGraph
    from agentos.storage.report_snapshot import export_snapshot
    from tools.postgres_rehearsal import scoped_identity

    scope, _, project, _ = scoped_identity(admin, label)
    database = Database(make_conninfo(dsn, user='aos_runtime'))
    try:
        graph = ProjectGraph(database, scope, project)
        result = build(graph) if build is not None else None
        export_snapshot(None, target, graph=graph)
    finally:
        database.close()
    return result


def legacy_tables(target):
    """A writable connection to add retired operational tables to a closed snapshot."""
    database = sqlite3.connect(target)
    database.row_factory = sqlite3.Row
    return closing(database)


def check(backup, manifest):
    import json
    from agentos.storage.host_inventory import verify
    from agentos.storage.repository_recovery import verify as verify_repositories
    from agentos.storage.native_backup import verify as verify_backup
    from agentos.storage.database import StorageError
    from tools.postgres_core_proof import rejected
    inventory = json.loads((backup / 'host-inventory.json').read_bytes())
    coverage = verify(backup / 'host', inventory)
    assert coverage['reconciled'] and coverage['unknown_entries'] == 0
    assert coverage['complete'] and coverage['retained_epochs_verified'] == 1
    assert coverage['repository_count'] == 2 and verify_repositories(backup / 'host', inventory) == 2
    assert (backup / 'host/secrets/private-fixture').read_text() == 'secret fixture never printed'
    assert (backup / 'host/graph.sqlite3.epoch-001-retired').read_text() == 'retired source also retained'
    assert (backup / 'host/planning-streams/project/principal/current.jsonl').read_text() == 'unfinished native transcript'
    for item in inventory['repositories']['items']:
        selected = backup / 'host' / item['directory']
        if item['root'].endswith('/repository'):
            assert (selected / 'working/tracked.txt').read_text() == 'unstaged\n'
            assert (selected / 'working/ignored.txt').read_text() == 'ignored content also retained'
            assert 'staged' in (selected / 'staged.patch').read_text()
            assert 'outside-link' in item['symlinks_not_followed']
            assert not (selected / 'working/outside-link').exists()
        else:
            assert (selected / 'working/untracked-topic.txt').read_text() == 'worktree uncommitted content'
    assert manifest['host_coverage'] == coverage
    # The independent host inventory catches a missing member even if it is
    # also removed from the enclosing file list.
    selected = backup / 'host/secrets/private-fixture'
    hidden = selected.with_name('temporarily-absent')
    original = (backup / 'manifest.json').read_bytes()
    changed = json.loads(original)
    changed['files'].pop('host/secrets/private-fixture')
    try:
        selected.rename(hidden)
        (backup / 'manifest.json').write_text(json.dumps(changed))
        rejected(StorageError, lambda: verify_backup(backup))
    finally:
        hidden.rename(selected)
        (backup / 'manifest.json').write_bytes(original)


def missing_repository(root, state):
    from unittest.mock import patch
    from agentos.storage.repository_recovery import capture
    with patch.object(RepositoryRegistry, '_load', return_value={'fixture': {'root': str(root / 'absent')}}):
        result = capture(state, root / 'missing-repository-capture', set())
    assert not result['items'] and result['unresolved'][0]['code'] == 'repository_root_unavailable_or_symlink'


def incomplete_history(root, private):
    from agentos.storage.host_inventory import capture, verify
    from agentos.storage.database import StorageError
    from tools.postgres_core_proof import rejected
    state, target = root / 'historical-state', root / 'historical-capture'
    private(state / 'archive/epoch-001/old.sqlite3', 'retained bytes')
    write_json(state / 'archive/epoch-001/manifest.json', {'database': 'old.sqlite3',
        'database_sha256': 'sha256:' + '0' * 64})
    private(state / 'worktrees/old/.git', 'gitdir: /unavailable-fixture-only/git')
    private(state / 'worktrees/old/uncommitted.txt', 'preserve orphan working data')
    inventory = capture(state, target)
    coverage = verify(target, inventory)
    assert coverage['capture_complete'] and not coverage['complete']
    assert len(coverage['unresolved_archive_integrity']) == 1
    assert coverage['unresolved_git_dependencies'] == 1
    assert (target / 'worktrees/old/uncommitted.txt').read_text() == 'preserve orphan working data'
    (target / 'archive/epoch-001/old.sqlite3').write_text('changed after capture')
    rejected(StorageError, lambda: verify(target, inventory))
