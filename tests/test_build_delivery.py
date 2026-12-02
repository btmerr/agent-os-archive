"""Delivery boundaries on disposable PostgreSQL, Git and static directories."""
import io
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
from unittest.mock import Mock, patch

from agentos import build_delivery, static_publication
from agentos.errors import ServiceError
from tests.native_case import NativeCase
from tests.support import git


class BuildDeliveryTest(NativeCase):
    def setUp(self):
        super().setUp()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        git(self.repo, 'init', '-qb', 'main')
        git(self.repo, 'config', 'user.name', 'Test')
        git(self.repo, 'config', 'user.email', 'test@example.invalid')
        (self.repo / 'index.html').write_text('new page')
        git(self.repo, 'add', '.')
        git(self.repo, 'commit', '-qm', 'page')
        self.sha = git(self.repo, 'rev-parse', 'HEAD')
        git(self.repo, 'remote', 'add', 'origin', str(self.repo))
        self.output = self.root / 'site'
        self.output.mkdir()
        (self.output / 'index.html').write_text('old page')
        self.target = {'directory': str(self.output), 'url': 'http://127.0.0.1:9999/', 'files': ['index.html']}
        config = self.root / 'publication-targets.json'
        config.write_text(json.dumps({str(self.repo): self.target}))
        config.chmod(0o600)
        self.run = self.graph.put_node('Run', {'engine': 'claude'}, {'creator': 'fixture'})
        self.merge = self.graph.put_node('Receipt', {'effect': 'merge', 'run': self.run.id, 'sha': self.sha}, {'creator': 'fixture'})
        self.graph.put_edge(self.merge.id, self.run.id, 'receipt_of')
        self.detail = {'mission_id': 'fixture', 'mission_digest': 'digest', 'run_id': self.run.id, 'state': 'MERGED',
            'mission': {'delivery': {'endpoint': 'live'}, 'repository': {'root': str(self.repo), 'base_branch': 'main'}},
            'outcome_receipt': {'claims': {'merged': {'status': 'confirmed'}, 'pull_request': {'status': 'confirmed'}, 'verified': {'status': 'confirmed'}, 'independently_reviewed': {'status': 'confirmed'}},
                'completion_certificate': {'complete': True, 'candidate_binding': {'candidate_head': self.sha}}}}
        def receipt(run, effect):
            return next((n for _, n in self.graph.neighbors(run, edge_type='receipt_of', direction='in')
                         if n.payload.get('effect') == effect), None)
        self.service = SimpleNamespace(state_root=self.root, graph=self.graph, show=lambda _: self.detail,
                                       _receipt_for=receipt, merge_delivered=Mock())

    def test_native_publication_records_observed_bytes_once(self):
        binding = build_delivery.view(self.service, self.detail)['binding_digest']
        with patch('agentos.static_publication.urlopen', side_effect=lambda *a, **k: io.BytesIO(b'new page')):
            first = build_delivery.perform(self.service, 'fixture', actor='owner', owner=True, binding_digest=binding)
            second = build_delivery.perform(self.service, 'fixture', actor='owner', owner=True, binding_digest=binding)
        self.assertEqual(first['receipt_id'], second['receipt_id'])
        self.assertEqual((self.output / 'index.html').read_text(), 'new page')
        self.assertEqual(self.graph.require(first['receipt_id']).payload['deployed_commit'], self.sha)

    def test_reader_and_stale_binding_cannot_publish(self):
        binding = build_delivery.view(self.service, self.detail)['binding_digest']
        for owner, token in [(False, binding), (True, 'stale')]:
            with self.assertRaises(ServiceError):
                build_delivery.perform(self.service, 'fixture', actor='reader', owner=owner, binding_digest=token)
        self.assertEqual((self.output / 'index.html').read_text(), 'old page')

    def test_target_change_invalidates_approval(self):
        binding = build_delivery.view(self.service, self.detail)['binding_digest']
        p = self.root / 'publication-targets.json'
        target = {**self.target, 'url': 'http://127.0.0.1:9998/'}
        p.write_text(json.dumps({str(self.repo): target}))
        with self.assertRaisesRegex(ServiceError, 'delivery.result_changed'):
            build_delivery.perform(self.service, 'fixture', actor='owner', owner=True, binding_digest=binding)

    def test_newer_main_is_not_overwritten_by_old_merge(self):
        (self.repo / 'index.html').write_text('newer')
        git(self.repo, 'commit', '-qam', 'newer')
        with self.assertRaisesRegex(ServiceError, 'delivery.newer_revision'):
            static_publication.publish(self.service, self.detail, self.target, actor='owner')
        self.assertEqual((self.output / 'index.html').read_text(), 'old page')

    def test_failed_observation_never_records_deploy_receipt(self):
        with patch('agentos.static_publication.urlopen', return_value=io.BytesIO(b'wrong')):
            with self.assertRaisesRegex(ServiceError, 'delivery.observation_failed'):
                static_publication.publish(self.service, self.detail, self.target, actor='owner')
        self.assertIsNone(self.service._receipt_for(self.run.id, 'deploy'))

    def test_unconfigured_destination_is_a_named_remaining_step(self):
        (self.root / 'publication-targets.json').unlink()
        view = build_delivery.view(self.service, self.detail)
        self.assertEqual(view['remaining'], ['deployed'])
        self.assertIsNone(view['action'])
        self.assertIn('configure', view['reason'])
        self.detail['state'] = 'SPEC_READY'
        before_approval = build_delivery.view(self.service, self.detail)
        self.assertIn('configure', before_approval['reason'])
        self.assertIsNone(before_approval['action'])

    def test_symlink_and_traversal_destinations_refused(self):
        for files in [['../index.html'], ['index.html', '../bad.js']]:
            with self.assertRaises(ValueError):
                static_publication.validate_target({**self.target, 'files': files})
        (self.output / 'index.html').unlink()
        (self.output / 'index.html').symlink_to(self.repo / 'index.html')
        with self.assertRaises(ValueError):
            static_publication.validate_target(self.target)

    def test_exact_source_revision_supplies_title(self):
        node = self.graph.put_node('Idea', {'text': 'Add motion preferences', 'status': 'queued'}, {'creator': 'fixture'})
        binding = {'work_id': 'idea-' + node.id, 'revision_id': node.id, 'revision_digest': node.digest}
        result = build_delivery.source_work(self.graph, binding)
        self.assertEqual(result['title'], 'Add motion preferences')
        self.assertEqual(result['revision_digest'], node.digest)
        self.assertEqual(build_delivery.source_work(self.graph, {**binding, 'revision_digest': 'stale'})['title'], 'Source Work')

    def test_legacy_live_request_is_not_reduced_to_pr(self):
        self.assertEqual(build_delivery.endpoint({'included_scope': ['Deliver through the existing private game URL.']}), 'live')
        self.assertEqual(build_delivery.endpoint({'delivery': {'endpoint': 'pull_request'}}), 'pull_request')

    def test_complete_candidate_still_has_unfinished_live_delivery(self):
        from agentos.build_product import project_build_detail
        detail = {**self.detail, 'state': 'DRAFT_READY', 'goal': 'Publish this result',
                  'pull_request_url': 'https://example.invalid/pr/1'}
        result = project_build_detail(detail)
        risk = next(step for step in result['proof_spine'] if step['key'] == 'unresolved_risk')
        self.assertIn('deploy', risk['missing_evidence'])
        self.assertNotEqual(risk['status'], 'confirmed')

    def test_pending_live_result_is_not_finished_in_list(self):
        mission = self.mission('publish', payload={'delivery': {'endpoint': 'live'}})
        result = {'state': 'Finished'}
        build_delivery.project_summary(self.service, {'mission_id': mission.id, 'run_id': self.run.id}, result)
        self.assertEqual(result['state'], 'Ready to review')

    def test_finished_build_links_to_recorded_publication_not_changed_config(self):
        from agentos.build_product import BuildProduct
        receipt = self.graph.put_node('Receipt', {'effect': 'deploy', 'run': self.run.id,
            'url': 'https://example.invalid/recorded/'}, {'creator': 'fixture'})
        self.graph.put_edge(receipt.id, self.run.id, 'receipt_of')
        self.detail['outcome_receipt']['claims']['deployed'] = {'status': 'confirmed'}
        self.service.open_decisions = lambda: []
        with patch('agentos.build_product.project_intent_trace', return_value={}):
            view = BuildProduct(self.service).get('fixture')
        self.assertEqual(view['result_action']['label'], 'Open live result')
        self.assertEqual(view['result_action']['url'], 'https://example.invalid/recorded/')

    def test_work_keeps_merged_live_request_actionable_until_publication(self):
        from agentos.work_product import WorkProduct, _build_status
        mission = self.mission('publish-work', payload={'delivery': {'endpoint': 'live'}})
        work = WorkProduct(self.service)
        work._work_settlements[mission.id] = SimpleNamespace(merged=True, displayed_state='MERGED')
        row = work._mission_status_row(mission, {mission.id: {'state': 'MERGED', 'run_id': self.run.id}})
        self.assertTrue(row['publication_pending'])
        self.assertEqual(_build_status(row)[1], 'Ready to review')

    def test_merge_requires_verified_independent_review_and_exact_owner_binding(self):
        detail = {**self.detail, 'state': 'DRAFT_READY'}
        self.detail = detail
        detail['outcome_receipt']['claims'].pop('independently_reviewed')
        self.assertIsNone(build_delivery.view(self.service, detail)['action'])
        detail['outcome_receipt']['claims'].update(verified={'status': 'confirmed'}, independently_reviewed={'status': 'confirmed'})
        current = build_delivery.view(self.service, detail)
        build_delivery.perform(self.service, 'fixture', owner=True, actor='owner', binding_digest=current['binding_digest'])
        self.service.merge_delivered.assert_called_once_with('fixture', delegated_by='owner')
