"""Native catalog enrollment is explicit, journaled, narrow and repeatable."""
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from uuid import UUID
from unittest.mock import patch
from contextlib import redirect_stdout
import io
import json

from agentos.repositories import RepositoryError, RepositoryRegistry
from agentos.storage.database import StorageError
from agentos.storage.repository_enrollment import enroll, check_link
from tests.native_case import NativeCase
from tests.support import git


class RepositoryEnrollmentTest(NativeCase):
    def setUp(self):
        super().setUp()
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.repo = self.root / 'clone/btmerr/fixture'
        self.repo.mkdir(parents=True)
        git(self.repo, 'init', '-q')
        git(self.repo, 'remote', 'add', 'origin', 'https://github.com/btmerr/fixture.git')
        self.host = self.identities.host(self.scope.workspace, 'test-host')
        self.graph.runtime_config = {'host': self.host, 'worker_projects': [str(self.project)]}
        self.service = SimpleNamespace(graph=self.graph)
        metadata = patch('agentos.storage.repository_enrollment.github_repository_id', return_value='12345')
        metadata.start()
        self.addCleanup(metadata.stop)

    def enroll(self, **options):
        return enroll(self.admin, workspace=self.scope.workspace, host=self.host,
                      principal=options.pop('principal', self.scope.principal), root=self.repo,
                      slug=options.pop('slug', 'btmerr/fixture'), repository_id='12345', **options)

    def test_preview_is_read_only_and_apply_is_idempotent(self):
        before = self.graph.mutation_token()
        self.enroll()
        self.assertEqual(before, self.graph.mutation_token())
        first = self.enroll(apply=True)
        position = self.graph.mutation_token()
        second = self.enroll(apply=True)
        self.assertEqual(first['project'], second['project'])
        self.assertFalse(second['created_checkout'])
        self.assertFalse(second['created_membership'])
        self.assertEqual(position, self.graph.mutation_token())
        with self.database.transaction(self.scope) as conn:
            self.assertEqual(conn.execute('SELECT role FROM memberships WHERE workspace_id=%s AND project_id=%s AND principal_id=%s',
                (self.scope.workspace, UUID(first['project']), self.scope.principal)).fetchone()['role'], 'owner')

    def test_link_cannot_claim_success_until_catalog_and_worker_are_ready(self):
        with self.assertRaisesRegex(RepositoryError, 'enrollment_required'):
            check_link(self.service, self.repo, 'btmerr/fixture')
        result = self.enroll(apply=True)
        with self.assertRaisesRegex(RepositoryError, 'worker_enrollment_required'):
            check_link(self.service, self.repo, 'btmerr/fixture')
        self.graph.runtime_config['worker_projects'].append(result['project'])
        check_link(self.service, self.repo, 'btmerr/fixture')

    def test_failed_native_link_is_not_saved_as_linked(self):
        registry = RepositoryRegistry(self.root / 'state', clone_root=self.root / 'clone',
                                      link_check=lambda root, slug: check_link(self.service, root, slug))
        registry._jobs['job'] = {}
        registry._link('job', 'btmerr/fixture', {})
        self.assertEqual(registry.job('job')['status'], 'failed')
        self.assertEqual(registry.job('job')['error']['code'], 'repository.enrollment_required')
        self.assertEqual(registry._load(), {})

    def test_reader_cannot_be_enrolled_as_owner(self):
        with self.assertRaisesRegex(StorageError, 'owner_or_host_required'):
            self.enroll(apply=True, principal=self.reader)

    def test_existing_membership_is_not_elevated(self):
        project = self.identities.project(self.scope.workspace, 'fixture', provider='github', provider_repository_id='12345')
        self.identities.membership(self.scope.workspace, project, self.scope.principal, 'reader')
        with self.assertRaisesRegex(StorageError, 'membership_conflict'):
            self.enroll(apply=True)

    def test_conflicting_checkout_and_wrong_origin_are_refused(self):
        self.identities.bind_checkout(self.scope.workspace, self.host, str(self.repo), self.private)
        with self.assertRaisesRegex(StorageError, 'checkout_conflict'):
            self.enroll(apply=True)
        with self.assertRaisesRegex(StorageError, 'identity_mismatch'):
            self.enroll(apply=True, slug='btmerr/other')

    def test_unrelated_principal_gets_no_new_membership(self):
        result = self.enroll(apply=True)
        with self.database.transaction(self.scope) as conn:
            self.assertIsNone(conn.execute('SELECT role FROM memberships WHERE workspace_id=%s AND project_id=%s AND principal_id=%s',
                (self.scope.workspace, UUID(result['project']), self.reader)).fetchone())

    def agent(self, subject, provider='legacy-agent-api'):
        person = self.identities.person(self.scope.workspace, 'agent-' + subject)
        return self.identities.principal(self.scope.workspace, person, provider=provider, subject=subject)

    def role(self, project, principal):
        """Read through the admin connection: runtime scopes only see their own membership rows."""
        found = self.admin.execute('SELECT role FROM agentos.memberships WHERE workspace_id=%s AND project_id=%s AND principal_id=%s',
                                   (self.scope.workspace, UUID(project), principal)).fetchone()
        return found[0] if found else None

    def test_active_agent_principals_become_writers_and_nothing_else_changes(self):
        agent, revoked, other = self.agent('legacy-agent'), self.agent('stale'), self.agent('other', provider='fixture')
        self.identities.revoke(self.scope.workspace, revoked)
        before = self.graph.mutation_token()
        preview = self.enroll()
        self.assertEqual(preview['created_agent_memberships'], [str(agent)])
        self.assertEqual(before, self.graph.mutation_token())
        result = self.enroll(apply=True)
        self.assertEqual(result['created_agent_memberships'], [str(agent)])
        self.assertEqual(self.role(result['project'], agent), 'writer')
        self.assertIsNone(self.role(result['project'], revoked))
        self.assertIsNone(self.role(result['project'], other))
        self.assertEqual(self.role(result['project'], self.scope.principal), 'owner')
        position = self.graph.mutation_token()
        again = self.enroll(apply=True)
        self.assertEqual(again['created_agent_memberships'], [])
        self.assertEqual(position, self.graph.mutation_token())
        self.assertEqual(self.role(result['project'], agent), 'writer')

    def test_agent_principal_with_an_existing_role_is_not_changed(self):
        project = self.identities.project(self.scope.workspace, 'fixture', provider='github', provider_repository_id='12345')
        limited = self.agent('limited')
        self.identities.membership(self.scope.workspace, project, limited, 'reader')
        result = self.enroll(apply=True)
        self.assertEqual(result['created_agent_memberships'], [])
        self.assertEqual(self.role(str(project), limited), 'reader')

    def test_registry_records_the_checkout_once_and_keeps_other_entries(self):
        registry = RepositoryRegistry(self.root / 'state', clone_root=self.root / 'clone')
        self.assertTrue(registry.register('btmerr/fixture', self.repo, apply=False))
        self.assertFalse(registry.path.exists())
        self.assertTrue(registry.register('btmerr/fixture', self.repo))
        self.assertFalse(registry.register('btmerr/fixture', self.root / 'clone/elsewhere'))
        self.assertTrue(registry.register('btmerr/second', self.root / 'clone/second'))
        rows = registry._load()
        self.assertEqual(sorted(rows), ['github.com/btmerr/fixture', 'github.com/btmerr/second'])
        self.assertEqual(rows['github.com/btmerr/fixture']['root'], str(self.repo))
        self.assertEqual(rows['github.com/btmerr/fixture']['status'], 'linked')
        self.assertEqual(rows['github.com/btmerr/fixture']['defaults']['planning'], 'codex')
        self.assertEqual([row['slug'] for row in registry.list() if row['root'] == str(self.repo)], ['btmerr/fixture'])

    def test_wrong_provider_identity_is_not_linked(self):
        result = self.enroll(apply=True)
        self.graph.runtime_config['worker_projects'].append(result['project'])
        with patch('agentos.storage.repository_enrollment.github_repository_id', return_value='different'):
            with self.assertRaisesRegex(RepositoryError, 'catalog_identity_mismatch'):
                check_link(self.service, self.repo, 'btmerr/fixture')

    def test_cli_enables_only_the_enrolled_project_and_preserves_config(self):
        from agentos.storage.repository_enrollment import main
        config = self.root / 'postgres.json'
        config.write_text(json.dumps({'version': 1, 'workspace': str(self.scope.workspace),
            'principal': str(self.scope.principal), 'project': str(self.project), 'host': str(self.host),
            'dsn_file': str(self.root / 'runtime.dsn'), 'blobs_dir': str(self.root / 'blobs'),
            'worker_projects': [str(self.project)], 'retained_setting': 'unchanged'}))
        config.chmod(0o600)
        dsn = self.root / 'admin.dsn'
        dsn.write_text(self.dsn)
        dsn.chmod(0o600)
        state = self.root / 'state'
        RepositoryRegistry(state).register('btmerr/existing', self.root / 'clone/existing')
        argv = ['enroll', '--config', str(config), '--admin-dsn-file', str(dsn), '--root', str(self.repo),
                '--slug', 'btmerr/fixture', '--apply', '--enable-worker', '--state-root', str(state)]
        with patch('sys.argv', argv[:-3]), redirect_stdout(io.StringIO()) as output, \
                patch('agentos.storage.repository_enrollment.state_root', return_value=self.root / 'default-state'):
            main()
        self.assertTrue(json.loads(output.getvalue())['created_registry_entry'])
        self.assertEqual(sorted(RepositoryRegistry(self.root / 'default-state')._load()), ['github.com/btmerr/fixture'])
        self.assertEqual(sorted(RepositoryRegistry(state)._load()), ['github.com/btmerr/existing'])
        with patch('sys.argv', argv), redirect_stdout(io.StringIO()) as output:
            main()
        result = json.loads(output.getvalue())
        self.assertTrue(result['created_registry_entry'])
        updated = json.loads(config.read_text())
        self.assertEqual(updated['worker_projects'], [str(self.project), result['project']])
        self.assertEqual(updated['retained_setting'], 'unchanged')
        self.assertEqual(config.stat().st_mode & 0o777, 0o600)
        registered = RepositoryRegistry(state)._load()
        self.assertEqual(sorted(registered), ['github.com/btmerr/existing', 'github.com/btmerr/fixture'])
        self.assertEqual(registered['github.com/btmerr/fixture']['root'], str(self.repo))
        with patch('sys.argv', argv), redirect_stdout(io.StringIO()) as output:
            main()
        self.assertFalse(json.loads(output.getvalue())['created_registry_entry'])
        self.assertEqual(json.loads(config.read_text()), updated)
        self.assertEqual(RepositoryRegistry(state)._load(), registered)

    def fly_host(self, name, path='/data/agentos/repository'):
        from agentos.runner.remote import RemoteHost
        return RemoteHost(name=name, destination=f'fly:{name}', repository_path=path, engines=('codex',), kind='fly')

    def test_fly_workers_get_their_own_folder_for_each_repository(self):
        from agentos.storage.placement import project_host, worker_repository_path
        from agentos.storage.repository_enrollment import enroll_fly_workers
        from agentos.runner.remote import RemoteHost
        project = UUID(self.enroll(apply=True)['project'])
        ssh = RemoteHost(name='mac', destination='mac', repository_path='/srv/repo', engines=('codex',))
        hosts = [self.fly_host('fly-codex-x'), ssh]
        self.assertIsNone(worker_repository_path(ssh, 'btmerr/fixture'))
        self.assertIsNone(worker_repository_path(hosts[0], '../escape'))
        run = lambda apply: enroll_fly_workers(self.admin, workspace=self.scope.workspace, core_host=self.host,
                                               root=self.repo, hosts=hosts, apply=apply)
        before = self.graph.mutation_token()
        preview = run(False)
        self.assertEqual(before, self.graph.mutation_token())
        self.assertEqual(preview['fly_workers'], [{'host': 'fly-codex-x', 'root': '/data/agentos/repositories/btmerr/fixture',
                                                  'created_host': True, 'created_checkout': True}])
        with self.database.transaction(self.scope) as conn:
            self.assertIsNone(project_host(conn, self.scope, project, hosts[0], 'btmerr/fixture'))
        run(True)
        position = self.graph.mutation_token()
        self.assertFalse(run(True)['fly_workers'][0]['created_checkout'])
        self.assertEqual(position, self.graph.mutation_token())
        with self.database.transaction(self.scope) as conn:
            served = project_host(conn, self.scope, project, hosts[0], 'btmerr/fixture')
            self.assertEqual((served.name, served.repository_path),
                             ('fly-codex-x', '/data/agentos/repositories/btmerr/fixture'))
            self.assertIsNone(project_host(conn, self.scope, self.project, hosts[0], 'btmerr/fixture'))

    def test_a_fly_worker_folder_bound_to_another_project_is_refused(self):
        from agentos.storage.repository_enrollment import enroll_fly_workers
        self.enroll(apply=True)
        worker = self.identities.host(self.scope.workspace, 'fly-codex-y')
        self.identities.bind_checkout(self.scope.workspace, worker, '/data/agentos/repositories/btmerr/fixture', self.private)
        with self.assertRaisesRegex(StorageError, 'checkout_conflict'):
            enroll_fly_workers(self.admin, workspace=self.scope.workspace, core_host=self.host, root=self.repo,
                               hosts=[self.fly_host('fly-codex-y')], apply=True)
        with self.assertRaisesRegex(StorageError, 'enrollment_required'):
            enroll_fly_workers(self.admin, workspace=self.scope.workspace, core_host=worker, root=self.repo,
                               hosts=[self.fly_host('fly-codex-y')], apply=True)

    def test_cli_binds_fly_workers_when_asked(self):
        from agentos.storage.repository_enrollment import main
        config = self.root / 'postgres.json'
        config.write_text(json.dumps({'version': 1, 'workspace': str(self.scope.workspace),
            'principal': str(self.scope.principal), 'project': str(self.project), 'host': str(self.host),
            'dsn_file': str(self.root / 'runtime.dsn'), 'blobs_dir': str(self.root / 'blobs')}))
        config.chmod(0o600)
        dsn = self.root / 'admin.dsn'
        dsn.write_text(self.dsn)
        dsn.chmod(0o600)
        argv = ['enroll', '--config', str(config), '--admin-dsn-file', str(dsn), '--root', str(self.repo),
                '--slug', 'btmerr/fixture', '--apply', '--fly-workers', '--state-root', str(self.root / 'state')]
        with patch('sys.argv', argv), redirect_stdout(io.StringIO()) as output, \
                patch('agentos.runner.remote.load_hosts', return_value=[self.fly_host('fly-claude-z')]):
            main()
        self.assertEqual(json.loads(output.getvalue())['fly_workers'],
                         [{'host': 'fly-claude-z', 'root': '/data/agentos/repositories/btmerr/fixture',
                           'created_host': True, 'created_checkout': True}])

    def test_placement_uses_the_enrolled_worker_folder(self):
        from agentos.storage import service_launch
        from agentos.storage.repository_enrollment import enroll_fly_workers
        project = UUID(self.enroll(apply=True)['project'])
        worker = self.fly_host('fly-codex-w')
        excluded = []

        def scorer(mission_id, engine, payload, running, *, only, exclude):
            excluded.append(exclude)
            return None if ('fly-codex-w', 'codex') in exclude else worker
        service = SimpleNamespace(graph=SimpleNamespace(database=self.database, scope=self.scope, project=project),
                                  state_root=self.root, _select_remote_with_canary=scorer,
                                  _remote_selection_identities={id(worker): 'registry-1'},
                                  _runs_locally=lambda engine, requirement: False, engines={})
        payload = {'repository': {'slug': 'btmerr/fixture', 'root': str(self.repo)}}
        idle = SimpleNamespace(running_by_host={})
        with patch.object(service_launch, 'load_hosts', return_value=[worker]), \
                patch.object(service_launch, 'is_remote_only', return_value=True):
            host, blocker = service_launch.select_host(service, 'm', 'codex', payload, idle)
            self.assertIsNone(host)
            self.assertIn('no host advertises engine codex', blocker)
            enroll_fly_workers(self.admin, workspace=self.scope.workspace, core_host=self.host, root=self.repo,
                               hosts=[worker], apply=True)
            host, blocker = service_launch.select_host(service, 'm', 'codex', payload, idle)
        self.assertIsNone(blocker)
        self.assertEqual((host.name, host.repository_path), ('fly-codex-w', '/data/agentos/repositories/btmerr/fixture'))
        self.assertEqual(service._remote_selection_identities, {id(host): 'registry-1'})
        self.assertEqual(excluded[-1], frozenset())
