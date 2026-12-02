"""Watchdog owner reminders are read again only when the project or the clock changes them.

The infra watchdog pages a Serve outage through the scoped project graph and
the existing APNs channel. Serve HTTP and APNs are recording fakes here.
"""

from contextlib import contextmanager
from datetime import datetime, timezone
import importlib.util
import json
from pathlib import Path
import tempfile
import threading
import time
from types import SimpleNamespace
from unittest import mock

from cryptography.hazmat.primitives.asymmetric import ec

from agentos.apns import APNSChannel, APNSConfig
from agentos.attention import Notifier
from agentos.service import MissionService
from agentos.storage.database import StorageError
from agentos.storage.project_graph import ProjectGraph
from agentos.storage.push_registry import PushRegistry
from agentos.storage.watchdog import observations
from agentos.system_health import OPERATOR_ATTENTION, PUSH_RETRY_SECONDS, answered, cards, deliver_condition
from tests.native_case import NativeCase
from tests.test_apns import Response, Transport
from tests.test_infra_watchdog import front_door_fixture
from agentos import system_health
from tests import test_brain_planning_native as planning_native

_SPEC = importlib.util.spec_from_file_location(
    "infra_watchdog_native", Path(__file__).resolve().parent.parent / "tools" / "infra_watchdog.py")
wd = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(wd)


class ProductReadingNativeTest(NativeCase):
    def setUp(self):
        super().setUp()
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        (self.root / 'infra-watchdog').mkdir()
        self.service = SimpleNamespace(graph=self.graph, state_root=self.root, notifier=mock.Mock())
        self.now = time.time()
        self.identity = 'github.com/btmerr/agent-os-v1'
        self.enterContext(mock.patch.dict('os.environ', {'AGENTOS_CORE_RELEASE_REPOSITORY': 'btmerr/agent-os-v1'}))

    def reading(self, *, broken=True, at=None):
        at = self.now if at is None else at
        pages = front_door_fixture(at, broken=broken)
        reading = wd.observe_front_door(lambda path: pages[path], at)['reading']
        wd.write_status(str(self.root / 'infra-watchdog'), {},
                        {'product_readings': {'front_door': reading}}, at)
        return reading

    def trusted(self, node, **changes):
        return system_health.trusted_product_reading(self.graph, node.id,
            **{'project': str(self.project), 'repository_identity': self.identity,
               'now': self.now + 1, **changes})

    def test_actual_product_failure_is_retained_once_across_sweeps_and_restart(self):
        reading = self.reading()
        pager = system_health.SystemHealthPager(self.service, started_at=self.now)
        first = pager.sweep(self.now)['product_readings']
        node = self.graph.require(first['event_id'])
        self.assertEqual(first['status'], 'failed')
        self.assertEqual(node.provenance['creator'], system_health.PRODUCT_READING_PRODUCER)
        self.assertEqual((node.payload['workspace'], node.payload['project'], node.payload['repository_identity']),
                         (str(self.scope.workspace), str(self.project), self.identity))
        self.assertEqual(node.payload['reading'], reading)
        self.assertEqual(self.trusted(node), node)
        self.assertEqual(pager.sweep(self.now + 30)['product_readings']['event_id'], node.id)
        restarted = system_health.SystemHealthPager(self.service, started_at=self.now)
        self.assertEqual(restarted.sweep(self.now + 60)['product_readings']['event_id'], node.id)
        self.assertEqual(len(self.graph.events_with_kind_prefix(kind_prefix=system_health.PRODUCT_READING_KIND)), 1)
        self.assertEqual(self.graph.events_with_kind_prefix(kind_prefix='operator_brain.monitor_episode'), [])
        self.reading(broken=False, at=self.now + 1)
        healthy = system_health.retain_product_readings(self.service, now=self.now + 2)
        healthy_node = self.graph.require(healthy['event_id'])
        self.assertIsNotNone(self.trusted(healthy_node, status='healthy', now=self.now + 2))
        self.assertIsNone(self.trusted(healthy_node))
        self.assertIsNotNone(self.trusted(node))

    def test_wrong_scope_producer_definition_target_and_stale_readings_are_not_evidence(self):
        from agentos.ids import content_digest
        self.reading()
        result = system_health.retain_product_readings(self.service, now=self.now + 1)
        node = self.graph.require(result['event_id'])
        for changes in ({'project': str(self.private)}, {'repository_identity': 'github.com/other/repo'},
                        {'target': {**node.payload['reading']['target'], 'commit': 'd' * 40}},
                        {'now': self.now + 300}):
            with self.subTest(changes=changes):
                self.assertIsNone(self.trusted(node, **changes))
        forged = self.graph.put_node('Event', node.payload, {'creator': 'caller'})
        self.assertIsNone(self.trusted(forged))
        for changed in ({'definition': {**system_health.FRONT_DOOR_DEFINITION, 'version': 2}},
                        {'definition': {**system_health.FRONT_DOOR_DEFINITION, 'version': True}},
                        {'status': ['failed']}, {'observed_at': float('inf')}):
            reading = {**node.payload['reading'], **changed}
            if changed.get('observed_at') == float('inf'):
                self.assertFalse(system_health._valid_product_reading(reading, self.now))
                continue
            payload = {**node.payload, 'reading': reading, 'reading_digest': content_digest(reading)}
            other = self.graph.put_node('Event', payload, {'creator': system_health.PRODUCT_READING_PRODUCER})
            self.assertIsNone(self.trusted(other))
        self.assertEqual(system_health.retain_product_readings(self.service, now=self.now + 300)['status'], 'unavailable')

    def test_unprivate_symlink_missing_scope_and_unavailable_probe_do_not_admit_a_failure(self):
        self.reading()
        path = self.root / 'infra-watchdog' / 'status.json'
        path.chmod(0o644)
        self.assertEqual(system_health.retain_product_readings(self.service, now=self.now)['status'], 'unavailable')
        path.chmod(0o600)
        with mock.patch.dict('os.environ', {'AGENTOS_CORE_RELEASE_REPOSITORY': ''}):
            self.assertEqual(system_health.retain_product_readings(self.service, now=self.now)['status'], 'unavailable')
        other = path.with_name('other.json')
        path.rename(other)
        path.symlink_to(other)
        self.assertEqual(system_health.retain_product_readings(self.service, now=self.now)['status'], 'unavailable')
        path.unlink()
        pages = front_door_fixture(self.now)
        pages['/api/v1/readiness'] = (200, 'application/json', b'{}')
        reading = wd.observe_front_door(lambda route: pages[route], self.now)['reading']
        wd.write_status(str(path.parent), {}, {'product_readings': {'front_door': reading}}, self.now)
        result = system_health.retain_product_readings(self.service, now=self.now + 1)
        self.assertEqual(result['status'], 'unavailable')
        self.assertIsNone(self.trusted(self.graph.require(result['event_id']), status='unavailable'))
        # An attention caller's source label is never this producer's observation.
        card = system_health.page_condition(self.service, 'front_door', message='caller claim',
                                            source=system_health.PRODUCT_READING_PRODUCER)
        self.assertIsNone(system_health.trusted_product_reading(self.graph, card['decision'],
            project=str(self.project), repository_identity=self.identity, now=self.now))


class TechnicalOutcomeNativeTest(planning_native.PlanningCapabilitiesNativeTest):
    """Actual native grants/admission and temporary Git; no provider or live HTTP."""

    def setUp(self):
        super().setUp()
        self.repair = self.repair_launch_fixture()
        self.admission, owned = self.repair['admit']()
        self.assertTrue(owned)
        self.arguments = {'goal': self.repair['goal'], 'episode_id': self.repair['episode'].payload['episode_id'],
                          'repository_identity': self.brain._repository_identity(), 'brain_epoch': 2}

    def outcome(self, **changes):
        return system_health.technical_outcome(self.graph, **{**self.arguments, **changes})

    def failed_again(self):
        first = self.graph.require(self.repair['episode'].payload['first_observation_id']).payload['reading']
        at = time.time()
        identity = {key: value for key, value in first['target'].items() if key != 'base_url'}
        pages = front_door_fixture(at, **{**identity, 'instance_id': 'restarted-serve'})
        reading = wd.observe_front_door(lambda path: pages[path], at)['reading']
        wd.write_status(str(self.service.state_root / 'infra-watchdog'), {},
                        {'product_readings': {'front_door': reading}}, at)
        with mock.patch.dict('os.environ', {'AGENTOS_CORE_RELEASE_REPOSITORY': 'btmerr/fixture'}):
            retained = system_health.retain_product_readings(self.service, now=at)
        return self.graph.require(retained['event_id'])

    def merge(self, fixture=None):
        fixture = self.repair if fixture is None else fixture
        mission, reservation = fixture['mission'], fixture['reservation']
        root = self.repo / 'web'
        root.mkdir(exist_ok=True)
        path = mission.payload['writable_paths'][0]
        (self.repo / path).write_text('<script src="/work.js"></script>' if path.endswith('.html')
                                     else 'console.log(' + repr(mission.id) + ');\n')
        planning_native._git(self.repo, 'add', path)
        planning_native._git(self.repo, 'commit', '-m', 'Repair the actual fixture asset')
        commit = planning_native._git(self.repo, 'rev-parse', 'HEAD')
        planning_native._git(self.repo, 'update-ref', 'refs/remotes/origin/main', commit)
        run_dir = self.root / 'runs' / reservation['run_id']
        run = self.graph.put_node('Run', {'engine': 'codex', 'supervisor_pid': 999999, 'run_dir': str(run_dir)},
            {'creator': str(self.scope.principal), 'mission': mission.id}, node_id=reservation['run_id'])
        self.graph.put_edge(mission.id, run.id, 'executed_as')
        self.advance(mission.id, ('RUNNING', 'launch'), run_id=run.id)
        self.service.registry.record(SimpleNamespace(run_node_id=run.id, supervisor_pid=999999,
                                                      paths=SimpleNamespace(run_dir=run_dir)))
        fixture['store'].transfer_to_run(reservation['reservation_id'], fixture['token'])
        self.advance(mission.id, ('VERIFYING', 'verify_begin'), ('REVIEWING', 'review_begin'),
                     ('DRAFT_READY', 'delivered'), ('MERGED', 'merge_finalized'), run_id=run.id)
        self.service.registry.mark(run.id, 'finished')
        receipt = self.graph.put_node('Receipt', {'effect': 'merge', 'run': run.id, 'sha': commit}, {'creator': 'agentos'})
        self.graph.put_edge(receipt.id, mission.id, 'receipt_of')
        return commit

    def observe(self, commit, *, broken=False, at=None, **identity):
        at = time.time() if at is None else at
        tree = planning_native._git(self.repo, 'show', '-s', '--format=%T', commit)
        pages = front_door_fixture(at, broken=broken, commit=commit, tree=tree, **identity)
        html = planning_native._git(self.repo, 'show', commit + ':web/index.html').encode()
        pages['/'] = pages['/work'] = (200, 'text/html', html)
        def fetch(path):
            if path in pages:
                return pages[path]
            if path == '/work.js' and not broken:
                return (200, 'text/javascript', planning_native._git(self.repo, 'show', commit + ':web/work.js').encode())
            return 404, 'text/plain', b'missing'
        reading = wd.observe_front_door(fetch, at)['reading']
        wd.write_status(str(self.service.state_root / 'infra-watchdog'), {},
                        {'product_readings': {'front_door': reading}}, at)
        with mock.patch.dict('os.environ', {'AGENTOS_CORE_RELEASE_REPOSITORY': 'btmerr/fixture'}):
            retained = system_health.retain_product_readings(self.service, now=at)
        return self.graph.require(retained['event_id'])

    def deployment(self, commit, *, record=True, fixture=None, **changes):
        from agentos.storage.deploy_state import record_receipts
        from agentos.goal_acceptance import _binding
        fixture = self.repair if fixture is None else fixture
        _, merge = _binding(self.graph, fixture['mission'].id)
        health = {'status': 'ready', 'commit': commit, 'image_digest': 'sha256:' + 'c' * 64,
                  'machine_id': 'machine-1', 'observed_at': time.time(),
                  'tree': planning_native._git(self.repo, 'show', '-s', '--format=%T', commit), **changes}
        if record:
            effect = record_receipts(self.graph, [merge], commit, health)
            self.assertEqual(len(effect['recorded']), 1, effect)
        attestation = {'schema': 1, 'deployed_commit': commit, 'checkout': str(self.repo),
            'remote': {'name': 'origin', 'url': 'https://github.com/btmerr/fixture.git'},
            'fly_core': {'deployed_commit': commit, 'image_digest': health['image_digest'],
                         'machine_id': health['machine_id'], 'proved_at': health['observed_at']}}
        path = self.service.state_root / 'continuous-deploy.json'
        path.write_text(json.dumps(attestation))
        path.chmod(0o600)
        return attestation

    def test_canonical_merge_deployment_and_fresh_actual_probe_resolve_without_accepting_goal(self):
        self.assertEqual(self.outcome()['status'], 'not_yet_merged')
        commit = self.merge()
        self.deployment(commit)
        source = self.observe(commit)
        unknown = self.graph.put_node('Event', {'kind': 'verification.command.dispatch',
            'operation_id': 'historical-identity-unavailable', 'outcome': 'unknown'}, {'creator': 'agentos'})
        before = self.graph.mutation_token()
        with mock.patch('subprocess.run', side_effect=AssertionError('sensing must not run a child')):
            result = self.outcome()
        self.assertEqual(result['status'], 'technically_resolved_awaiting_owner', result)
        self.assertEqual(result['source_event_id'], source.id)
        self.assertEqual(self.graph.mutation_token(), before)
        self.assertEqual(self.graph.require(unknown.id), unknown)
        self.assertEqual(self.brain._active_intent_node().id, self.repair['goal'].id)
        self.assertEqual(self.planner.calls, [])
        self.assertEqual(self.brain_provider.calls, [])
        self.brain.conversational_intent('/pause')
        self.assertEqual(self.outcome()['status'], 'blocked')
        self.brain.conversational_intent('/resume')
        self.assertEqual(self.outcome()['status'], 'technically_resolved_awaiting_owner')

    def test_wrong_older_failed_stale_image_machine_or_predeployment_probe_cannot_resolve(self):
        commit = self.merge()
        self.deployment(commit)
        old = planning_native._git(self.repo, 'rev-parse', 'HEAD^')
        for observed, changes in ((old, {}), (commit, {'image_digest': 'sha256:' + 'd' * 64}),
                                  (commit, {'machine_id': 'other-machine'}), (commit, {'broken': True}),
                                  (commit, {'at': time.time() - 100})):
            with self.subTest(commit=observed, changes=changes):
                self.observe(observed, **changes)
                self.assertNotEqual(self.outcome()['status'], 'technically_resolved_awaiting_owner')
        source = self.observe(commit)
        self.assertEqual(self.outcome()['status'], 'technically_resolved_awaiting_owner')
        self.assertEqual(self.outcome(now=source.payload['reading']['observed_at'] + 121)['status'], 'waiting_deployed_probe')
        self.observe(commit, broken=True)
        self.assertEqual(self.outcome()['status'], 'waiting_deployed_probe', 'new failure hides old healthy reading')

    def test_descendant_refresh_proves_real_git_outside_transactions_and_records_actual_receipt(self):
        from agentos import live_proof
        commit = self.merge()
        (self.repo / 'later.txt').write_text('a later canonical release\n')
        planning_native._git(self.repo, 'add', 'later.txt')
        planning_native._git(self.repo, 'commit', '-m', 'A later release contains the repair')
        descendant = planning_native._git(self.repo, 'rev-parse', 'HEAD')
        self.deployment(descendant, record=False)
        self.observe(descendant)
        self.assertEqual(self.outcome()['status'], 'waiting_deployed_probe')
        real = live_proof.WorktreeManager._run_git
        def actual_git(*args, **kwargs):
            self.assertFalse(self.graph.database.transaction_active)
            return real(*args, **kwargs)
        with mock.patch.object(live_proof.WorktreeManager, '_run_git', side_effect=actual_git) as git:
            result = system_health.refresh_repair_deployment(self.service, **self.arguments)
        self.assertEqual(result['status'], 'technically_resolved_awaiting_owner', result)
        self.assertTrue(git.called)
        self.assertEqual(len(result['receipt_effect']['recorded']), 1)
        receipt = self.graph.require(result['deploy_receipt_id'])
        self.assertEqual((receipt.payload['merge_commit'], receipt.payload['deployed_commit']), (commit, descendant))
        before = self.graph.mutation_token()
        self.assertEqual(system_health.refresh_repair_deployment(self.service, **self.arguments)['status'],
                         'technically_resolved_awaiting_owner')
        self.assertEqual(self.graph.mutation_token(), before)

    def test_explicit_replacement_resolves_product_without_rewriting_failed_unknown_predecessor(self):
        self.finish_repair_run(self.repair)
        replacement = self.repair_successor(self.repair, path='web/index.html')
        self.assertTrue(replacement['admit']()[1])
        commit = self.merge(replacement)
        self.deployment(commit, fixture=replacement)
        self.observe(commit)
        old_run = self.repair['reservation']['run_id']
        unknown = self.graph.put_node('Event', {'kind': 'verification.command.dispatch',
            'operation_id': 'historical-identity-unavailable', 'outcome': 'unknown'}, {'creator': 'agentos'})
        self.graph.put_edge(old_run, unknown.id, 'produced')
        before = self.graph.mutation_token()
        result = self.outcome()
        self.assertEqual(result['status'], 'technically_resolved_awaiting_owner', result)
        self.assertEqual(result['mission_id'], replacement['mission'].id)
        self.assertEqual(self.service._mission_row(self.repair['mission'].id)['state'], 'FAILED')
        self.assertEqual(self.graph.require(unknown.id), unknown)
        self.assertEqual(self.graph.mutation_token(), before)
        self.assertEqual(self.brain._active_intent_node().id, self.repair['goal'].id)

    def test_replacement_derived_under_a_new_goal_resolves_without_covering_failed_predecessor(self):
        from agentos import brain_delegation
        first = self.repair
        self.finish_repair_run(first)
        second = self.repair_after_goal_change(first)
        goal, episode, mission = second['goal'], second['episode'], second['mission']
        self.assertEqual(episode.payload['episode_id'], first['episode'].payload['episode_id'])
        self.assertNotIn(first['mission'].id, second['grant'].payload['mission_ids'])
        self.assertTrue(second['admit']()[1])
        self.arguments['goal'] = goal
        commit = self.merge(second)
        self.deployment(commit, fixture=second)
        self.observe(commit)
        unknown = self.graph.put_node('Event', {'kind': 'verification.command.dispatch',
            'operation_id': 'historical-identity-unavailable', 'outcome': 'unknown'}, {'creator': 'agentos'})
        self.graph.put_edge(first['reservation']['run_id'], unknown.id, 'produced')
        before = self.graph.mutation_token()
        result = self.outcome()
        self.assertEqual(result['status'], 'technically_resolved_awaiting_owner', result)
        self.assertEqual(result['mission_id'], mission.id)
        self.assertEqual(self.graph.mutation_token(), before)
        retained = system_health.retain_repair_outcome(self.service, **self.arguments)
        self.assertEqual(retained['status'], 'technically_resolved_awaiting_owner', retained)
        self.assertEqual(system_health.retain_repair_outcome(self.service, **self.arguments)['event_id'], retained['event_id'])
        self.assertEqual(self.service._mission_row(first['mission'].id)['state'], 'FAILED')
        self.assertEqual(self.graph.require(unknown.id), unknown)
        self.assertEqual(self.brain._active_intent_node().id, goal.id)
        self.assertEqual(self.brain._goal_lifecycle(goal.id)['status'], 'active')
        # A later valid grant that names only the failed predecessor cannot
        # credit the merged replacement under a different Goal.
        self.goal = self.brain.nudge(goal.payload['statement'] + '\n## Context\nOwner restricts the next grant to '
                                     + first['mission'].id + '.')
        restricted = self.graph.require(self.goal['id'])
        grant, _ = brain_delegation.create_decision(self.graph, goal=restricted,
            idea_ids=[], mission_ids=[first['mission'].id], repo_root=self.brain.repo_root,
            repository_identity=self.arguments['repository_identity'], brain_epoch=2, actor=self.brain.actor)
        self.service.answer_decision(decision_id=grant.id, choice='authorize',
                                    approver=str(self.scope.principal), channel='browser')
        self.assertEqual(self.outcome(goal=restricted)['status'], 'blocked')

    def test_two_admitted_merged_repairs_are_ambiguous_and_revocation_blocks_resolution(self):
        commit = self.merge()
        replacement = self.repair_successor(self.repair)
        self.assertTrue(replacement['admit']()[1])
        self.merge(replacement)
        self.assertEqual(self.outcome()['blocker'], 'ambiguous_merged_repairs')
        self.brain.conversational_intent('/pause')
        self.assertEqual(self.outcome()['status'], 'blocked')
        self.assertEqual(self.service._mission_row(self.repair['mission'].id)['state'], 'MERGED')
        self.assertNotEqual(commit, planning_native._git(self.repo, 'rev-parse', 'HEAD'))

    def test_refresh_rechecks_authority_and_attestation_after_actual_git(self):
        from agentos import live_proof
        commit = self.merge()
        self.deployment(commit, record=False)
        self.observe(commit)
        real = live_proof.WorktreeManager._run_git
        def pause_after_git(*args, **kwargs):
            result = real(*args, **kwargs)
            self.brain.conversational_intent('/pause')
            return result
        with mock.patch.object(live_proof.WorktreeManager, '_run_git', side_effect=pause_after_git):
            self.assertEqual(system_health.refresh_repair_deployment(self.service, **self.arguments)['status'], 'blocked')
        self.brain.conversational_intent('/resume')
        def change_after_git(*args, **kwargs):
            result = real(*args, **kwargs)
            path = self.service.state_root / 'continuous-deploy.json'
            state = json.loads(path.read_text())
            state['fly_core']['machine_id'] = 'replacement-machine'
            path.write_text(json.dumps(state))
            return result
        with mock.patch.object(live_proof.WorktreeManager, '_run_git', side_effect=change_after_git):
            result = system_health.refresh_repair_deployment(self.service, **self.arguments)
            self.assertEqual(result['blocker'], 'deployment_refresh_changed')
            self.assertEqual(result['status'], 'waiting_deployed_probe')
        self.assertEqual([node for node in self.graph.nodes_of_type('Receipt') if node.payload.get('effect') == 'deploy'], [])

    def test_refresh_waits_for_a_new_probe_but_blocks_invalid_attestation_proof(self):
        from agentos import brain_progress
        commit = self.merge()
        self.assertEqual(system_health.refresh_repair_deployment(self.service, **self.arguments)['status'], 'waiting_deployed_probe')
        self.observe(commit)
        path = self.service.state_root / 'continuous-deploy.json'
        path.write_text('{malformed')
        result = system_health.refresh_repair_deployment(self.service, **self.arguments)
        self.assertEqual((result['status'], result['blocker']), ('blocked', 'release_attestation_malformed'))
        for _ in range(2):
            propagated = brain_progress._retain_repair_episode(self.brain, self.arguments['goal'])
            self.assertEqual((propagated['status'], propagated['refusal']),
                             ('blocked', 'release_attestation_malformed'))
        attention = [card for card in system_health.cards(self.graph, system_health.OPERATOR_ATTENTION)
                     if card.payload.get('source') == 'repair:' + self.arguments['goal'].id]
        self.assertEqual(len(attention), 1)
        self.assertIn('release_attestation_malformed', attention[0].payload['why_now'])
        self.deployment(commit, record=False)
        path.chmod(0o666)
        result = system_health.refresh_repair_deployment(self.service, **self.arguments)
        self.assertEqual((result['status'], result['blocker']), ('blocked', 'release_attestation_not_owner_controlled'))
        path.chmod(0o600)
        attested = self.deployment(commit, record=False)
        # A valid identity observed after this probe needs another probe;
        # it is not a permanent proof refusal.
        result = system_health.refresh_repair_deployment(self.service, **self.arguments)
        self.assertEqual((result['status'], result['blocker']), ('waiting_deployed_probe', 'probe_predates_deployment'))
        self.observe(commit)
        attested['fly_core']['proved_at'] = 0
        path.write_text(json.dumps(attested))
        result = system_health.refresh_repair_deployment(self.service, **self.arguments)
        self.assertEqual((result['status'], result['blocker']), ('blocked', 'deployment_predates_merge'))

    def test_new_healthy_machine_waits_for_release_attestation_without_paging(self):
        from copy import deepcopy
        from agentos import brain_progress
        commit = self.merge()
        attested = self.deployment(commit, record=False)
        self.observe(commit)
        path = self.service.state_root / 'continuous-deploy.json'
        previous = deepcopy(attested)
        previous['deployed_commit'] = previous['fly_core']['deployed_commit'] = 'd' * 40
        previous['fly_core'].update(image_digest='sha256:' + 'e' * 64, machine_id='previous-machine')
        path.write_text(json.dumps(previous))
        result = system_health.refresh_repair_deployment(self.service, **self.arguments)
        self.assertEqual((result['status'], result['blocker']),
                         ('waiting_deployed_probe', 'release_attestation_mismatch'))
        for _ in range(2):
            self.assertIsNone(brain_progress._retain_repair_episode(self.brain, self.arguments['goal']))
        self.assertEqual(system_health.cards(self.graph, system_health.OPERATOR_ATTENTION), [])
        path.write_text(json.dumps(attested))
        self.observe(commit)
        result = brain_progress._retain_repair_episode(self.brain, self.arguments['goal'])
        self.assertEqual(result['status'], 'acted')
        self.assertEqual(self.outcome()['status'], 'technically_resolved_awaiting_owner')
        self.assertEqual(system_health.cards(self.graph, system_health.OPERATOR_ATTENTION), [])

    def test_unrelated_real_git_commit_and_competing_run_attribution_are_refused(self):
        commit = self.merge()
        tree = planning_native._git(self.repo, 'show', '-s', '--format=%T', commit)
        unrelated = planning_native._git(self.repo, 'commit-tree', tree, '-m', 'An unrelated healthy build')
        self.deployment(unrelated, record=False)
        source = self.observe(unrelated)
        self.assertEqual(source.payload['reading']['status'], 'healthy')
        self.assertEqual(system_health.refresh_repair_deployment(self.service, **self.arguments)['blocker'],
                         'deployed_merge_ancestry_unproven')
        self.deployment(commit, record=False)
        self.observe(commit)
        self.graph.put_node('Receipt', {'effect': 'merge', 'sha': commit, 'run': 'unrelated-run'}, {'creator': 'caller'})
        result = system_health.refresh_repair_deployment(self.service, **self.arguments)
        self.assertEqual(result['blocker'], 'deployment_attribution_ambiguous')
        self.assertEqual([node for node in self.graph.nodes_of_type('Receipt') if node.payload.get('effect') == 'deploy'], [])

    def test_generic_deployment_without_actual_tree_is_insufficient(self):
        commit = self.merge()
        state = self.deployment(commit, record=False)
        self.observe(commit)
        payload = {'effect': 'deploy', 'run': self.repair['reservation']['run_id'], 'merge_commit': commit,
            'deployed_commit': commit, 'candidate_sha': commit, 'health': {
                'status': 'ready', 'commit': commit, 'image_digest': state['fly_core']['image_digest'],
                'machine_id': 'machine-1', 'observed_at': state['fly_core']['proved_at']}}
        node = self.graph.put_node('Receipt', payload, {'creator': 'agentos', 'mission': self.repair['mission'].id})
        self.graph.put_edge(node.id, self.repair['mission'].id, 'receipt_of')
        self.assertEqual(self.outcome()['status'], 'waiting_deployed_probe')

    def test_retained_resolution_allows_only_a_later_same_target_recurrence(self):
        commit = self.merge()
        self.deployment(commit)
        self.observe(commit)
        retained = system_health.retain_repair_outcome(self.service, **self.arguments)
        self.assertEqual(retained['status'], 'technically_resolved_awaiting_owner', retained)
        witness = self.graph.require(retained['event_id'])
        self.assertEqual(set(witness.payload), {'kind', 'schema', 'binding', 'outcome', 'evidence', 'observed_at'})
        before = self.graph.mutation_token()
        self.assertEqual(system_health.retain_repair_outcome(self.service, **self.arguments)['event_id'], witness.id)
        self.assertEqual(self.graph.mutation_token(), before)
        def validate(identity, goal=None):
            return system_health.validate_repair_recurrence(self.graph, self.arguments['episode_id'], identity,
                goal or self.arguments['goal'], self.arguments['repository_identity'], 2)
        self.assertIsNone(validate(self.repair['episode'].payload['first_observation_id']), 'an old anchor cannot reset attempts')
        self.assertIsNone(validate(self.observe(commit).id), 'healthy is not a new failed episode')
        self.assertIsNone(validate(self.observe(commit, broken=True).id), 'a different target version is not this recurrence')
        failed = self.failed_again()
        before = self.graph.mutation_token()
        with mock.patch('subprocess.run', side_effect=AssertionError('recurrence reads must not run a child')):
            self.assertEqual(validate(failed.id), witness)
        with mock.patch.object(system_health.time, 'time', return_value=time.time() + 600):
            self.assertEqual(validate(failed.id), witness, 'the immutable first anchor survives restart and elapsed time')
        self.assertEqual(self.graph.mutation_token(), before)
        self.brain.conversational_intent('/pause')
        self.assertIsNone(validate(failed.id))
        self.brain.conversational_intent('/resume')
        replacement = self.brain.nudge(self.arguments['goal'].payload['statement']
                                       + '\n## Context\nOwner continues the same monitor repair.')
        self.assertEqual(validate(failed.id, self.graph.require(replacement['id'])), witness,
                         'a new Goal cannot erase the historical proof, and still needs its own current grant')

    def test_no_bare_outcome_or_healthy_reading_can_reset_patch_attempts(self):
        from agentos import brain_progress
        self.assertEqual(system_health.retain_repair_outcome(self.service, **self.arguments)['status'], 'not_yet_merged')
        commit = self.merge()
        self.observe(commit)
        self.assertEqual(system_health.retain_repair_outcome(self.service, **self.arguments)['status'], 'waiting_deployed_probe')
        self.assertEqual(self.graph.events_with_kind_prefix(kind_prefix=system_health.REPAIR_OUTCOME_KIND), [])
        lineage = brain_progress.repair_episode_lineage(self.graph, **self.arguments)
        self.graph.put_node('Event', {'kind': system_health.REPAIR_OUTCOME_KIND,
            'schema': system_health.REPAIR_OUTCOME_SCHEMA, 'binding': lineage['binding'],
            'outcome': {'status': 'technically_resolved_awaiting_owner'}, 'evidence': {}, 'observed_at': time.time()},
            {'creator': system_health.PRODUCT_READING_PRODUCER})
        failed = self.failed_again()
        self.assertIsNone(system_health.validate_repair_recurrence(self.graph, self.arguments['episode_id'], failed.id,
            self.arguments['goal'], self.arguments['repository_identity'], 2))


# Reuse the native setup/helper methods without rerunning its unrelated cases.
for _name in dir(planning_native.PlanningCapabilitiesNativeTest):
    if _name.startswith('test_') and _name not in TechnicalOutcomeNativeTest.__dict__:
        setattr(TechnicalOutcomeNativeTest, _name, None)
del _name


class WatchdogReminderNativeTest(NativeCase):
    def setUp(self):
        super().setUp()
        self.service = SimpleNamespace(graph=self.graph, registry=SimpleNamespace(host='fixture-host', epoch=0),
                                       _age_seconds=MissionService._age_seconds, _age_label=MissionService._age_label)
        self.now = time.time() + 20000

    @contextmanager
    def statements(self):
        seen, metrics = [], self.database.query_metrics
        original = metrics.label
        with mock.patch.object(metrics, 'label', side_effect=lambda query: seen.append(str(query)) or original(query)):
            yield seen

    def decision(self, title, *, at=None):
        if at is None:
            return self.graph.put_node('Decision', {'title': title, 'options': ['acknowledge']}, {'creator': 'fixture'})
        stamp = datetime.fromtimestamp(at, timezone.utc).isoformat()
        with mock.patch('agentos.storage.graph.utc_now', return_value=stamp):
            return self.graph.put_node('Decision', {'title': title, 'options': ['acknowledge']}, {'creator': 'fixture'})

    def tick(self, now):
        """One watchdog observation and its checkpoints, as MissionService.watchdog runs them."""
        with self.statements() as seen:
            rows, reminders = observations(self.service, now)
            self.assertTrue(rows.finish())
            self.assertTrue(reminders.finish())
        # Both the indexed and the decoding reminder read compute approval_closed.
        return {item['decision_id'] for item in reminders}, sum('approval_closed' in sql for sql in seen)

    def test_unchanged_project_skips_the_reminder_read(self):
        first = self.decision('First')
        self.assertEqual(self.tick(self.now), ({first.id}, 1), 'one read on a cold cache: the page is its own horizon')
        # The page's own checkpoint is not a fact the read uses: the project rests at once.
        self.assertEqual(self.tick(self.now + 5), ({first.id}, 0))
        self.assertEqual(self.tick(self.now + 10), ({first.id}, 0))
        self.assertEqual(self.tick(self.now + 15), ({first.id}, 0))
        # Another project's traffic does not invalidate this project's reminders.
        ProjectGraph(self.database, self.scope, self.private).put_node(
            'Decision', {'title': 'Elsewhere', 'options': ['acknowledge']}, {'creator': 'fixture'})
        self.assertEqual(self.tick(self.now + 20), ({first.id}, 0))
        # A project write the read does not use costs nothing: idle Events,
        # readings and evidence were most of the old cache misses.
        self.graph.put_node('Event', {'kind': 'fixture.unrelated'}, {'creator': 'fixture'})
        self.assertEqual(self.tick(self.now + 25), ({first.id}, 0))
        second = self.decision('Second')
        self.assertEqual(self.tick(self.now + 35), ({first.id, second.id}, 1))
        self.assertEqual(self.tick(self.now + 37), ({first.id, second.id}, 0))
        answer = self.graph.put_node('Answer', {'choice': 'acknowledge'}, {'creator': 'fixture'})
        self.graph.put_edge(answer.id, first.id, 'answers')
        self.assertEqual(self.tick(self.now + 40), ({second.id}, 1))
        self.assertEqual(self.tick(self.now + 50), ({second.id}, 0))

    def test_a_build_change_or_merge_receipt_reads_again(self):
        from agentos.storage import watchdog
        card = self.decision('Approve')
        self.tick(self.now)
        self.assertEqual(self.tick(self.now + 5), ({card.id}, 0))
        self.mission('01MFIXTUREBUILD000000000001')
        self.assertEqual(self.tick(self.now + 10), ({card.id}, 1), 'a new Build row')
        self.assertEqual(self.tick(self.now + 15), ({card.id}, 0))
        self.graph.put_node('Receipt', {'effect': 'merge', 'run': 'fixture-run'}, {'creator': 'fixture'})
        self.assertEqual(self.tick(self.now + 20), ({card.id}, 1), 'a merge Receipt')
        self.assertEqual(self.tick(self.now + 25), ({card.id}, 0))
        self.graph.put_node('Receipt', {'effect': 'other'}, {'creator': 'fixture'})
        self.assertEqual(self.tick(self.now + 30), ({card.id}, 0), 'another Receipt is not read')
        # Without stored query documents the journal position stands in.
        with mock.patch('agentos.storage.query_documents.available', return_value=False):
            with self.graph.database.read_snapshot(self.graph.scope) as conn:
                self.assertEqual(watchdog._reminder_token(conn, self.graph)[0], 'journal')

    def test_a_decision_coming_of_age_is_read_without_a_project_write(self):
        old = self.decision('Old')
        young = self.decision('Young', at=self.now)
        self.assertEqual(self.tick(self.now), ({old.id}, 1))
        self.tick(self.now + 5)
        self.assertEqual(self.tick(self.now + 3600), ({old.id}, 0))
        self.assertEqual(self.tick(self.now + 7200 + 1), ({old.id, young.id}, 1))
        self.tick(self.now + 7200 + 5)
        self.assertEqual(self.tick(self.now + 7200 + 10), ({old.id, young.id}, 0))
        # A clock that moves backward is never served from a later reading.
        self.assertEqual(self.tick(self.now + 60)[0], {old.id})

    def test_reader_is_refused_before_any_cached_reminder(self):
        import psycopg
        self.decision('Owner card')
        self.tick(self.now)
        reading = SimpleNamespace(**{**vars(self.service), 'graph': self.reader_graph()})
        with self.assertRaises(psycopg.errors.InsufficientPrivilege):
            observations(reading, self.now + 5)


@contextmanager
def _storage_down():
    raise StorageError("storage.native_runtime_unavailable")
    yield


class WatchdogOutageDeliveryNativeTest(NativeCase):
    """Serve is down: each watchdog tick is a fresh Pager over the same state directory."""

    def setUp(self):
        super().setUp()
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.transport = Transport()
        self.config = APNSConfig("KEY123", "TEAM123", ec.generate_private_key(ec.SECP256R1()))
        self.clock = [time.time()]
        serve = mock.patch.object(wd.urllib.request, "urlopen", side_effect=OSError("serve down"))
        self.serve = serve.start()
        self.addCleanup(serve.stop)

    @contextmanager
    def outside(self, graph=None):
        graph = graph or self.graph
        notifier = Notifier(graph, channels=[APNSChannel(
            graph, self.root / "operational.db", self.config, transport=self.transport)])
        try:
            yield SimpleNamespace(graph=graph, state_root=self.root, notifier=notifier)
        finally:
            notifier.close()

    def pager(self, outside=None):
        return wd.Pager(str(self.root / "infra-watchdog"), "token", now_fn=lambda: self.clock[0],
                        outside=outside or self.outside)

    def tick(self, outside=None):
        self.clock[0] += PUSH_RETRY_SECONDS + 1
        pager = self.pager(outside)
        return pager.page("serve_readiness", "serve unreachable"), pager.deliveries.get("serve_readiness")

    def register(self):
        PushRegistry(self.graph).register({"device_id": "device-123", "token": "a" * 64,
                                           "bundle_id": "com.btm.agentos", "environment": "sandbox"})

    def cards(self, graph=None):
        return cards(graph or self.graph, OPERATOR_ATTENTION)

    def test_production_opener_uses_selected_scoped_graph_and_default_channel(self):
        host = self.identities.host(self.scope.workspace, "watchdog fixture")
        dsn = self.root / "runtime.dsn"
        dsn.write_text(self.runtime_dsn)
        dsn.chmod(0o600)
        config = self.root / "postgres.json"
        config.write_text(json.dumps({"version": 1, "workspace": str(self.scope.workspace),
            "principal": str(self.scope.principal), "project": str(self.project), "host": str(host),
            "dsn_file": str(dsn), "blobs_dir": str(self.root / "blobs")}))
        config.chmod(0o600)
        with mock.patch.object(APNSConfig, "from_environment", return_value=self.config):
            with wd._outside_service(self.root) as service:
                self.assertIsInstance(service.graph, ProjectGraph)
                self.assertEqual(service.graph.project, self.project)
                self.assertIsInstance(service.notifier._immediate_channels()[0], APNSChannel)
        pager = self.pager(outside=lambda: wd._outside_service(self.root / "missing"))
        self.assertFalse(pager.page("serve_readiness", "serve unreachable"))
        self.assertEqual(pager.deliveries["serve_readiness"]["push"], "unavailable")

    def test_recent_rejected_attempt_does_not_send_on_each_tick(self):
        self.register()
        self.transport.responses = [Response(503, "Shutdown"), Response(200)]
        self.assertFalse(self.tick()[0])
        self.clock[0] += 60
        pager = self.pager()
        self.assertFalse(pager.page("serve_readiness", "serve unreachable"))
        self.assertIn("attempted recently", pager.deliveries["serve_readiness"]["detail"])
        self.assertEqual(len(self.transport.calls), 1)
        self.assertTrue(self.tick()[0])

    def test_hung_request_does_not_accumulate_workers_on_later_ticks(self):
        from agentos.system_health import _OUTAGE_WORKERS
        self.register()
        release = threading.Event()
        entered = threading.Event()
        original = self.transport.post
        def hanging(*args, **kwargs):
            entered.set()
            release.wait()
            return original(*args, **kwargs)
        with self.outside() as service, mock.patch.object(self.transport, "post", side_effect=hanging):
            first = deliver_condition(service, "serve_readiness", episode="hung", now=self.clock[0], wait_seconds=0)
            self.assertTrue(entered.wait(2))
            key = (self.scope.workspace, self.project, "apns")
            worker = _OUTAGE_WORKERS[key]
            try:
                for _ in range(3):
                    later = deliver_condition(service, "serve_readiness", episode="hung",
                                              now=self.clock[0] + 600, wait_seconds=0)
                    self.assertEqual(later["detail"], "the previous APNs request is still running")
                self.assertEqual(first["push"], "pending")
                self.assertIs(_OUTAGE_WORKERS[key], worker)
            finally:
                release.set()
                worker._thread.join(5)
                _OUTAGE_WORKERS.pop(key, None)
            self.assertFalse(worker._thread.is_alive())
        self.assertEqual(len(self.transport.calls), 1)

    def test_outage_page_keeps_one_card_and_retries_the_push_until_apns_accepts(self):
        refused = "APNs accepted no request for a registered device"
        delivered, result = self.tick()
        self.assertFalse(delivered, "zero registered devices is not notification")
        (card,) = self.cards()
        self.assertEqual(result, {"card": card.id, "push": "pending", "detail": refused})
        self.assertEqual(self.transport.calls, [])
        self.register()
        self.transport.responses = [Response(503, "Shutdown"), Response(200)]
        self.assertEqual(self.tick(), (False, {"card": card.id, "push": "pending", "detail": refused}))
        self.assertEqual(self.tick(), (True, {"card": card.id, "push": "accepted"}))
        self.assertFalse(self.pager().page("serve_readiness", "serve unreachable"))
        self.assertEqual([item.id for item in self.cards()], [card.id])
        self.assertEqual([headers["apns-collapse-id"] for _, headers, _ in self.transport.calls],
                         [f"decision-{card.id}"] * 2)
        self.assertTrue(card.payload["episode"].startswith("serve_readiness@"))
        self.assertEqual(self.serve.call_count, 3)
        self.assertEqual(self.cards(ProjectGraph(self.database, self.scope, self.private)), [])

    def test_lost_acknowledgements_never_repeat_the_card(self):
        self.register()
        with mock.patch.object(Notifier, "_record_notification_outcome", side_effect=StorageError("stopped")), \
                mock.patch("builtins.print"):
            self.assertEqual(self.tick()[1]["detail"], "the APNs request has no recorded outcome")
        delivered, result = self.tick()
        self.assertTrue(delivered)
        self.assertEqual(len(self.transport.calls), 2, "a lost APNs outcome may repeat the push")
        # The process stops after APNs accepted, before the stamp says so.
        episode = Path(self.pager()._stamp("serve_readiness")).read_text().split()[2]
        self.pager()._write("serve_readiness", 0, 0, episode)
        self.assertEqual(self.tick(), (True, {"card": result["card"], "push": "accepted"}))
        self.assertEqual(len(self.transport.calls), 2)
        self.assertEqual([item.id for item in self.cards()], [result["card"]])

    def test_recovery_withdraws_the_card_and_cancels_the_pending_push(self):
        _, result = self.tick()
        self.assertFalse(self.pager(_storage_down).clear("serve_readiness"))
        self.assertFalse(answered(self.graph, self.graph.require(result["card"])))
        self.assertTrue(self.pager().clear("serve_readiness"))
        self.assertTrue(answered(self.graph, self.graph.require(result["card"])))
        self.register()
        self.assertFalse(self.pager().clear("serve_readiness"))
        with self.outside() as service:
            service.notifier.flush_due_digests(self.clock[0] + 3600)
        self.assertEqual(self.transport.calls, [], "a recovered condition sends no stale alert")
        delivered, retrip = self.tick()
        self.assertTrue(delivered)
        self.assertNotEqual(retrip["card"], result["card"])
        self.assertEqual(len(self.cards()), 2)
        self.assertEqual(len(self.transport.calls), 1)

    def test_unavailable_storage_or_a_read_only_principal_is_never_success(self):
        self.register()
        self.assertEqual(self.tick(_storage_down), (False, {"card": None, "push": "unavailable",
            "detail": "scoped graph unavailable (StorageError)"}))
        delivered, result = self.tick(lambda: self.outside(self.reader_graph()))
        self.assertFalse(delivered)
        self.assertEqual((result["card"], result["push"]), (None, "unavailable"))
        self.assertEqual(self.cards(), [])
        self.assertEqual(self.transport.calls, [])
        self.assertEqual(Path(self.pager()._stamp("serve_readiness")).read_text().split()[:2], ["0", "0"])
