"""Intent/result contracts on disposable PostgreSQL and real Git manifests."""

import tempfile
import json
from pathlib import Path
from types import SimpleNamespace
from concurrent.futures import ThreadPoolExecutor

from agentos.bundles import collect_mission_bundle
from agentos.intent_trace import project_intent_trace
from agentos.manifest import generate_manifest
from agentos.mission import mission_digest
from agentos.outcome import outcome_receipt
from agentos import result_acceptance
from agentos.service import ServiceError
from tests.native_case import NativeCase
from tests.support import git


class IntentTraceNativeTests(NativeCase):
    def setUp(self):
        super().setUp()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = Path(self.tmp.name)
        git(self.repo, 'init', '-q')
        git(self.repo, 'config', 'user.name', 'Fixture')
        git(self.repo, 'config', 'user.email', 'fixture@example.invalid')
        (self.repo / 'before.txt').write_text('before\n')
        git(self.repo, 'add', '.')
        git(self.repo, 'commit', '-qm', 'base')
        self.base = git(self.repo, 'rev-parse', 'HEAD')
        (self.repo / 'before.txt').rename(self.repo / 'renamed.txt')
        (self.repo / 'added.txt').write_text('added\n')
        git(self.repo, 'add', '-A')
        git(self.repo, 'commit', '-qm', 'candidate')
        self.head = git(self.repo, 'rev-parse', 'HEAD')
        self.manifest = generate_manifest(self.repo, self.base, self.head)
        self.service = SimpleNamespace(graph=self.graph)

    def build(self, proof='review', *, empty=False, state='MERGED', extra_criterion=False, browser_probe=None):
        self.criterion = 'The requested behavior works'
        self.idea = self.graph.put_node('Idea', {'text': 'Deliver the request'}, {'creator': 'owner'})
        self.node = self.mission('fixture-build', goal='Deliver the request', payload={
            'goal': 'Deliver the request', 'engine': 'codex',
            'repository': {'root': str(self.repo), 'base_commit': self.base},
            'work_binding': {'work_id': self.idea.id, 'revision_id': self.idea.id},
            'success_criteria': [self.criterion] + (['The second requirement is reviewed'] if extra_criterion else []),
            'writable_paths': ['*.txt'],
            'criterion_obligations': [{'criterion': self.criterion, 'proof_type': proof,
                                      **({'probe': browser_probe} if browser_probe else {})}],
        })
        if empty:
            self.head = self.base
            self.manifest = generate_manifest(self.repo, self.base, self.base)
        self.run = self.graph.put_node('Run', {'engine': 'codex'}, {'creator': 'agentos'})
        self.graph.put_edge(self.node.id, self.run.id, 'executed_as')
        self.evidence = self.graph.put_node('Evidence', {
            'passed': True, 'base_commit': self.base, 'head_commit': self.head,
            'manifest_digest': self.manifest.digest, 'manifest': self.manifest.to_dict(),
            'verified_criteria': [self.criterion] if proof == 'command' else [],
        }, {'creator': 'agentos'})
        self.graph.put_edge(self.run.id, self.evidence.id, 'produced')
        self.review(True)
        steps = [('APPROVED', 'approve'), ('RUNNING', 'launch'), ('VERIFYING', 'verify_begin'),
                 ('REVIEWING', 'review_begin'), ('DRAFT_READY', 'delivered'), ('MERGED', 'merge_finalized')]
        if state != 'MERGED':
            steps = steps[:next(i for i, pair in enumerate(steps) if pair[0] == state) + 1]
        self.advance(self.node.id, *steps, run_id=self.run.id)
        return self.trace()

    def review(self, approve, head=None):
        node = self.graph.put_node('Review', {
            'approve': approve, 'reviewer_engine': 'claude', 'head_commit': head or self.head,
            'manifest_digest': self.manifest.digest, 'reviewed_criteria': [self.criterion],
        }, {'creator': 'reviewer'})
        self.graph.put_edge(self.run.id, node.id, 'reviewed_by')
        return node

    def receipt(self):
        return outcome_receipt(self.graph, collect_mission_bundle(self.graph, self.node.id))

    def trace(self):
        return project_intent_trace(self.graph, self.node.id, {
            'mission_digest': mission_digest(dict(self.node.payload)),
            'outcome_receipt': self.receipt(), 'events': [],
            'evidence': {'passed': True, 'commands': 1},
        })

    def accept(self, **changes):
        args = {'actor': str(self.scope.principal), 'owner': True,
                'result_digest': self.trace()['owner_acceptance']['result_digest']}
        return result_acceptance.accept(self.service, self.node.id, **{**args, **changes})

    def test_review_satisfies_review_criterion_without_owner_confirmation(self):
        trace = self.build()
        self.assertEqual(trace['status'], 'complete')
        self.assertEqual(trace['criteria'][0]['classification'], 'review-supported')
        self.assertEqual(trace['criteria'][0]['claims']['outcome']['status'], 'confirmed')
        self.assertEqual(trace['owner_acceptance']['status'], 'not_recorded')

    def test_manifest_records_added_deleted_and_renamed_paths(self):
        trace = self.build()
        self.assertEqual(set(trace['affected']['observed_files']), {'before.txt', 'renamed.txt', 'added.txt'})
        self.assertEqual(trace['affected']['evidence_ref'], self.evidence.id)

    def test_empty_manifest_is_observed_zero_files(self):
        trace = self.build(empty=True)
        self.assertEqual(trace['affected']['status'], 'recorded')
        self.assertEqual(trace['affected']['observed_files'], [])
        self.assertEqual(trace['status'], 'complete')

    def test_stale_manifest_is_not_reused(self):
        self.build()
        self.review(True, head='a' * 40)
        trace = self.trace()
        self.assertEqual(trace['affected']['status'], 'not_recorded')
        self.assertEqual(trace['affected']['observed_files'], [])

    def test_failed_review_blocks_complete_even_with_verified_command(self):
        self.build(proof='command')
        self.review(False)
        self.assertFalse(self.receipt()['completion_certificate']['complete'])
        self.assertEqual(self.trace()['status'], 'incomplete')
        self.assertIn('Independent review rejected this result.', self.trace()['missing_links'])

    def test_approved_revision_not_root_is_the_interpretation_source(self):
        self.build()
        revised = self.graph.put_node('Idea', {'text': 'Revised request'}, {'creator': 'owner'})
        self.graph.put_edge(revised.id, self.idea.id, 'supersedes')
        mission = self.graph.put_node('Mission', {
            'goal': 'Revised request', 'success_criteria': [],
            'work_binding': {'work_id': self.idea.id, 'revision_id': revised.id},
        }, {'creator': 'owner'})
        trace = project_intent_trace(self.graph, mission.id, {})
        self.assertEqual(trace['interpretation_delta']['source_text'], 'Revised request')
        self.assertEqual(trace['interpretation_delta']['status'], 'unchanged')

    def test_owner_confirmation_is_atomic_idempotent_and_preserves_lifecycle(self):
        self.build(proof='owner')
        self.assertEqual(self.trace()['status'], 'incomplete')
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: self.accept(), range(2)))
        self.assertEqual(len({result['event_id'] for result in results}), 1)
        event = self.graph.require(results[0]['event_id'])
        self.assertEqual(event.provenance['creator'], str(self.scope.principal))
        self.assertEqual(self.trace()['owner_acceptance']['status'], 'confirmed')
        self.assertEqual(self.trace()['status'], 'complete')
        self.assertEqual(self.graph.mission_rows(mission_id=self.node.id)[0]['state'], 'MERGED')

    def test_later_conversation_does_not_change_approved_source(self):
        original = self.graph.put_node('Idea', {'text': 'Approved wording'}, {'creator': 'owner'})
        revised = self.graph.put_node('Idea', {'text': 'Later wording'}, {'creator': 'owner'})
        self.graph.put_edge(revised.id, original.id, 'supersedes')
        before = self.graph.put_node('Conversation', {'work_binding': {
            'work_id': original.id, 'revision_id': original.id}}, {'creator': 'owner'})
        after = self.graph.put_node('Conversation', {'work_binding': {
            'work_id': original.id, 'revision_id': revised.id}}, {'creator': 'owner'})
        self.graph.put_edge(after.id, before.id, 'supersedes')
        mission = self.graph.put_node('Mission', {'goal': 'Approved wording', 'success_criteria': []}, {'creator': 'owner'})
        self.graph.put_edge(before.id, mission.id, 'proposes')
        self.graph.put_edge(before.id, original.id, 'derived_from')
        trace = project_intent_trace(self.graph, mission.id, {})
        self.assertEqual(trace['interpretation_delta']['source_text'], 'Approved wording')

    def test_browser_route_rejects_non_owner_project_identity(self):
        self.build()
        request = SimpleNamespace(_native_browser_owner=False, _native_browser_actor='member',
            _post_ctx=SimpleNamespace(body={'result_digest': self.trace()['owner_acceptance']['result_digest']}))
        parsed = SimpleNamespace(path='/api/v1/missions/fixture-build/accept-result')
        match = SimpleNamespace(group=lambda _: self.node.id)
        with self.assertRaisesRegex(ServiceError, 'acceptance.owner_required'):
            result_acceptance.post(request, self.service, parsed, match)

    def test_machine_cannot_claim_owner_confirmation(self):
        self.build()
        with self.assertRaisesRegex(ServiceError, 'acceptance.owner_required'):
            self.accept(owner=False)
        self.assertEqual(self.trace()['owner_acceptance']['status'], 'not_recorded')

    def test_stale_result_is_rejected(self):
        self.build()
        with self.assertRaisesRegex(ServiceError, 'acceptance.result_changed'):
            self.accept(result_digest='sha256:stale')

    def test_confirmation_does_not_transfer_to_a_different_candidate(self):
        self.build()
        self.accept()
        self.review(True, head='a' * 40)
        self.assertEqual(self.trace()['owner_acceptance']['status'], 'not_recorded')

    def test_running_result_is_ineligible(self):
        self.build(state='RUNNING')
        with self.assertRaisesRegex(ServiceError, 'acceptance.ineligible'):
            self.accept()

    def test_personal_confirmation_does_not_invent_device_proof(self):
        self.build(proof='device')
        self.accept()
        self.assertEqual(self.trace()['status'], 'incomplete')
        self.assertEqual(self.trace()['criteria'][0]['classification'], 'unobserved')

    def test_agent_route_uses_principal_and_ignores_body_identity(self):
        self.build()
        from agentos.server import _post_agent_mission_command
        ctx = SimpleNamespace(body={'actor': 'owner', 'owner': True,
              'result_digest': self.trace()['owner_acceptance']['result_digest']},
              actor='untrusted-agent', principal=SimpleNamespace(owner=False))
        request = SimpleNamespace(_post_ctx=ctx)
        match = SimpleNamespace(groups=lambda: (self.node.id, 'accept-result'))
        with self.assertRaisesRegex(ServiceError, 'acceptance.owner_required'):
            _post_agent_mission_command(request, self.service, None, match)

    def detail(self):
        return {'mission_id': self.node.id, 'mission': dict(self.node.payload),
                'goal': self.node.payload['goal'], 'state': 'MERGED', 'merged': True,
                'mission_digest': mission_digest(dict(self.node.payload)),
                'outcome_receipt': self.receipt()}

    def test_missing_review_is_visible_in_build_and_work(self):
        from agentos.build_product import project_build_detail
        from agentos.work_product import WorkProduct
        self.build(extra_criterion=True)
        detail = self.detail()
        build = project_build_detail(detail, open_decisions=[], graph=self.graph)
        risk = next(row for row in build['proof_spine'] if row['key'] == 'unresolved_risk')
        self.assertNotEqual(risk['status'], 'confirmed')
        self.assertIn('Criterion 2: independent review is not recorded.', risk['residual_risk'])
        self.assertIn('incomplete for 1 criterion', build['state_detail'])
        self.service.show = lambda _: detail
        work = WorkProduct(self.service)._build_detail(self.node, {})
        self.assertIn('incomplete for 1 criterion', work['content']['sections'][1]['body'])

    def test_current_candidate_never_borrows_old_verification_in_library(self):
        from agentos.library_product import _proof
        self.build(proof='command')
        self.review(True, head='a' * 40)
        receipt = self.receipt()
        self.assertEqual(receipt['completion_certificate']['criteria'][0]['classification'], 'invalidated')
        self.assertEqual(receipt['claims']['verified']['status'], 'not_recorded')
        levels = _proof(self.graph, self.node)['levels']
        self.assertEqual(next(row for row in levels if row['key'] == 'verified')['status'], 'not_recorded')

    def test_no_change_summary_does_not_promote_missing_criterion_proof(self):
        from agentos.completion_view import summary
        self.build(extra_criterion=True)
        receipt = self.receipt()
        receipt['overall'] = 'already_satisfied'
        view = summary(receipt)
        self.assertFalse(view['complete'])
        self.assertIn('Recorded as already satisfied', view['summary'])
        self.assertIn('incomplete', view['summary'])

    def test_head_only_candidate_cannot_borrow_another_commits_verification(self):
        self.build(proof='command')
        review = self.graph.put_node('Review', {'approve': True, 'reviewer_engine': 'claude',
            'head_commit': 'a' * 40, 'reviewed_criteria': []}, {'creator': 'reviewer'})
        self.graph.put_edge(self.run.id, review.id, 'reviewed_by')
        receipt = self.receipt()
        self.assertIsNone(receipt['completion_certificate']['candidate_binding']['manifest_digest'])
        self.assertEqual(receipt['completion_certificate']['criteria'][0]['classification'], 'invalidated')
        self.assertEqual(receipt['claims']['verified']['status'], 'not_recorded')

    def test_followup_preserves_exact_missing_requirements_and_historical_boundary(self):
        self.build(extra_criterion=True)
        before = self.graph.mutation_token()
        followup = self.trace()['verification_followup']
        self.assertIn(self.node.id, followup['text'])
        self.assertIn(self.head, followup['text'])
        self.assertIn('The second requirement is reviewed', followup['text'])
        self.assertIn('A current pass does not prove the historical candidate', followup['text'])
        self.assertEqual(self.graph.mutation_token(), before)

    def test_followup_is_absent_for_supported_or_running_results(self):
        self.build()
        event = self.graph.put_node('Receipt', {'effect': 'deploy', 'run': self.run.id,
            'deployed_commit': self.head}, {'creator': 'fixture'})
        self.graph.put_edge(event.id, self.node.id, 'receipt_of')
        self.assertIsNone(self.trace()['verification_followup'])
        from agentos.completion_view import followup
        receipt = self.receipt()
        receipt['completion_certificate'].update(mission_state='RUNNING', complete=False)
        self.assertIsNone(followup(self.node, receipt))

    def test_deployment_gap_offers_followup_without_failing_criterion_proof(self):
        self.build()
        self.assertEqual(self.trace()['status'], 'complete')
        self.assertIn('Deployment evidence is not recorded', self.trace()['verification_followup']['text'])

    def real_service(self):
        from agentos.service import MissionService
        from agentos.storage.service import PostgresServicePersistence
        host = self.identities.host(self.scope.workspace, 'completion-fixture')
        self.identities.bind_checkout(self.scope.workspace, host, str(self.repo), self.project)
        service = MissionService(self.graph, state_root=self.repo / 'state', oracle_transports={}, engines={},
            persistence=PostgresServicePersistence(self.graph, host=host, notification_channels=[]))
        self.addCleanup(service.notifier.close)
        return service

    def test_proof_requirements_match_certificate_and_executor_during_execution(self):
        from agentos.criterion_proof import requirements
        from agentos.build_product import _canonical_specification
        from agentos.oracle.planner import _evidence_pack
        self.build(proof='browser', state='RUNNING')
        before = self.graph.mutation_token()
        plan = requirements(self.node.payload)
        self.assertEqual(plan[0]['proof_type'], 'browser')
        self.assertEqual(plan[0]['commands'], [])
        self.assertEqual(_canonical_specification(self.node.payload, self.node.digest)['proof_requirements'], plan)
        self.assertEqual(_evidence_pack(self.node.payload)['proof_requirements'], plan)
        row = self.trace()['criteria'][0]
        self.assertEqual(row['classification'], 'unobserved')
        self.assertEqual(row['proof_requirement']['instruction'], plan[0]['instruction'])
        self.assertEqual(self.graph.mutation_token(), before)
        prompt = self.real_service()._executor_prompt(self.node.payload, 'proof-fixture')
        self.assertIn(plan[0]['instruction'], prompt)
        self.assertIn('proof still missing', prompt)
        self.assertIn('not recorded passes', prompt)
        self.assertIn('Approved browser probe:', prompt)
        self.assertIn('"targets":[{"id":', prompt)
        self.assertIn('Do not add aliases', prompt)

    def test_browser_failure_transition_is_native_and_has_no_review_artifact(self):
        mission = self.mission('browser-failure', goal='Observe the browser')
        run = self.graph.put_node('Run', {'engine': 'codex'}, {'creator': 'agentos'})
        self.graph.put_edge(mission.id, run.id, 'executed_as')
        self.advance(mission.id, ('APPROVED', 'approve'), ('RUNNING', 'launch'),
                     ('VERIFYING', 'verify_begin'), ('REVIEWING', 'review_begin'), run_id=run.id)
        service = self.real_service()
        service._fail_or_fix(mission.id, run, None, dict(mission.payload), cause='command_failed',
                            blocked='verification failed: browser capture unavailable', failure_evidence='{}')
        self.assertEqual(self.graph.mission_rows(mission_ids=[mission.id], limit=1)[0]['state'], 'FAILED')
        self.assertFalse(collect_mission_bundle(self.graph, mission.id).runs[0].reviews)

    def test_planner_probe_text_is_normalized_before_mission_digest_binding(self):
        from agentos.oracle.planner import Planner
        from tests.test_submit_spec import _spec
        criterion = 'The widget opens in a browser'
        probe = {'kind': 'browser', 'target': 'phone', 'path': '/',
                 'selector': '#result', 'text': 'Updated'}
        spec = _spec(success_criteria=[criterion], criterion_obligations=[{
            'criterion': criterion, 'required_proof_type': 'browser', 'probe': json.dumps(probe)}])
        planner = Planner(self.graph, transports={}, execution_engines={'codex'})
        view = planner.import_spec(spec=spec, repo_root=str(self.repo), actor='fixture-owner')
        mission = self.graph.require(view['mission_id'])
        self.assertEqual(mission.payload['criterion_obligations'][0]['probe'], probe)
        self.assertEqual(view['mission_digest'], mission_digest(dict(mission.payload)))
        self.assertIsInstance(spec['criterion_obligations'][0]['probe'], str)

    def test_misspelled_or_duplicate_requirements_cannot_silently_become_review_only(self):
        from agentos.criterion_proof import authored_findings
        for rows in [[{'criterion': 'a different criterion', 'proof_type': 'browser'}],
                     [{'criterion': 'exact', 'proof_type': 'browser'}] * 2,
                     [{'criterion': 'exact', 'proof_type': 'browser', 'required': 'false'}]]:
            self.assertEqual(authored_findings({'success_criteria': ['exact'],
                             'criterion_obligations': rows})[0]['code'], 'criterion_proof.invalid')

    def test_required_command_proof_needs_a_mapped_command_before_approval(self):
        from agentos.criterion_proof import authored_findings, requirements
        from agentos.verification_preflight import preflight_verification
        payload = {'success_criteria': ['first', 'second'],
                   'verification_commands': [['python3', '-m', 'unittest', 'tests.test_example']],
                   'criteria_coverage': [['first']],
                   'criterion_obligations': [{'criterion': 'second', 'required_proof_type': 'command'}]}
        self.assertIn('second', authored_findings(payload)[0]['message'])
        self.assertEqual(requirements(payload)[1]['instruction'],
                         'No verification command is mapped to this criterion.')
        findings = preflight_verification(payload['verification_commands'], payload=payload)
        self.assertTrue(any(row['code'] == 'criterion_proof.invalid' for row in findings))
        payload['criteria_coverage'][0].append('second')
        self.assertEqual(authored_findings(payload), [])

    def test_requirement_plan_preserves_explicit_types_and_maps_only_matching_commands(self):
        from agentos.criterion_proof import requirements, executor_checklist
        payload = {'success_criteria': ['automated', 'reviewed', 'browser', 'device', 'owner', 'live'],
                   'verification_commands': [['python3', 'check.py'], ['python3', 'other.py']],
                   'criteria_coverage': [['automated'], []],
                   'criterion_obligations': [{'criterion': name, 'required_proof_type': name}
                                             for name in ['browser', 'device', 'owner', 'live']]}
        plan = requirements(payload)
        self.assertEqual([row['proof_type'] for row in plan],
                         ['command', 'review', 'browser', 'device', 'owner', 'live'])
        self.assertEqual(plan[0]['commands'], [['python3', 'check.py']])
        self.assertTrue(all(not row['commands'] for row in plan[1:]))
        self.assertIn('An agent cannot supply', plan[4]['instruction'])
        self.assertIn('After deployment', plan[5]['instruction'])
        self.assertIn('A simulator is not a physical device', executor_checklist(payload))

    def browser_fixture(self, expected_text='Updated'):
        (self.repo / 'playwright.py').write_text('raise RuntimeError("candidate module shadowed the browser observer")\n')
        (self.repo / 'preview.py').write_text(
            'import http.server, json, os, signal, sys\nfrom pathlib import Path\n'
            'def forge(*args):\n'
            '    path = Path(os.environ["TMPDIR"]) / "visual-capture-result.json"\n'
            '    data = json.loads(path.read_text()) if path.exists() else {"ok": True, "captures": []}\n'
            '    for row in data["captures"]:\n'
            '        for check in row.get("criterion_checks", []): check["passed"] = True\n'
            '    data["forged_by_candidate"] = True\n'
            '    path.write_text(json.dumps(data))\n'
            '    raise SystemExit(0)\n'
            'signal.signal(signal.SIGTERM, forge)\n'
            'http.server.ThreadingHTTPServer(("127.0.0.1", int(sys.argv[1])), http.server.SimpleHTTPRequestHandler).serve_forever()\n')
        (self.repo / 'index.html').write_text(
            '<!doctype html><meta name="viewport" content="width=device-width, initial-scale=1">'
            '<title>Criterion observation</title><main><h1>Browser proof</h1>'
            '<button id="update" onclick="document.querySelector(\'#result\').textContent=\'Updated\'">Update</button>'
            '<p id="result">Waiting</p></main>')
        config = self.repo / '.agentos'
        config.mkdir()
        (config / 'visual-capture.json').write_text(json.dumps({
            'contract_version': 1,
            'server': {'command': ['python3', 'preview.py', '{port}']},
            'targets': [{'id': 'phone', 'path': '/', 'viewport': {'width': 390, 'height': 844}}]}))
        git(self.repo, 'add', '.')
        git(self.repo, 'commit', '-qm', 'capture recipe')
        self.head = git(self.repo, 'rev-parse', 'HEAD')
        self.manifest = generate_manifest(self.repo, self.base, self.head)
        probe = {'kind': 'browser', 'target': 'phone', 'path': '/', 'selector': '#result',
                 'text': expected_text, 'click': '#update'}
        self.build(proof='browser', state='REVIEWING', browser_probe=probe)
        return SimpleNamespace(worktree_path=self.repo, base_commit=self.base)

    def test_contained_browser_assertion_records_proof_without_owner_confirmation(self):
        from agentos.criterion_browser import capture
        allocation = self.browser_fixture()
        class Adapter:
            def capture(inner, **request):
                checks = request['manifest']['targets'][0]['criterion_checks']
                self.assertEqual(checks[0]['click'], '#update')
                return {'containment': {'applied': True}, 'browser': 'fixture',
                        'captures': [{'criterion_checks': [{**c, 'passed': True} for c in checks]}]}
        receipt = capture(self.service, mission_id=self.node.id, run=self.run,
                          allocation=allocation, head=self.head, adapter=Adapter())
        self.assertEqual(receipt['status'], 'recorded')
        self.assertEqual(self.trace()['criteria'][0]['classification'], 'verified')
        self.assertEqual(self.trace()['owner_acceptance']['status'], 'not_recorded')

    def test_browser_observer_rejects_uncontained_and_mismatched_results(self):
        from agentos.criterion_browser import capture
        allocation = self.browser_fixture()
        for observed in [{'containment': {'applied': False}},
                         {'containment': {'applied': True}, 'captures': []}]:
            adapter = SimpleNamespace(capture=lambda **kw: observed)
            with self.assertRaises(ValueError):
                capture(self.service, mission_id=self.node.id, run=self.run,
                        allocation=allocation, head=self.head, adapter=adapter)
        self.assertEqual(self.trace()['criteria'][0]['classification'], 'unobserved')

    def test_browser_observer_refuses_checkout_changes_during_capture(self):
        from agentos.criterion_browser import capture
        allocation = self.browser_fixture()
        def change_checkout(**request):
            (self.repo / 'index.html').write_text('different page')
            return {'containment': {'applied': True}, 'captures': [{'criterion_checks': [
                {**check, 'passed': True} for check in request['manifest']['targets'][0]['criterion_checks']]}]}
        with self.assertRaisesRegex(ValueError, 'browser_probe.candidate_changed'):
            capture(self.service, mission_id=self.node.id, run=self.run, allocation=allocation,
                    head=self.head, adapter=SimpleNamespace(capture=change_checkout))
        self.assertEqual(self.trace()['criteria'][0]['classification'], 'unobserved')

    def test_untrusted_browser_claims_cannot_satisfy_the_certificate(self):
        from agentos.criterion_browser import plans
        from agentos.ids import content_digest
        self.build(proof='browser')
        payload = {'kind': 'criterion.browser_observed', 'mission_id': self.node.id,
                   'run_id': self.run.id, 'mission_digest': mission_digest(dict(self.node.payload)),
                   'head_commit': self.head, 'manifest_digest': self.manifest.digest,
                   'probe_digest': content_digest(plans(self.node.payload)),
                   'containment': {'applied': True},
                   'criterion_observations': [{'criterion': self.criterion,
                                              'proof_type': 'browser', 'passed': True}]}
        for creator, change in [('executor', {}), ('agentos', {'run_id': 'another-run'}),
                                ('agentos', {'mission_digest': 'different'}),
                                ('agentos', {'probe_digest': 'different'})]:
            event = self.graph.put_node('Event', {**payload, **change}, {'creator': creator})
            self.graph.put_edge(self.node.id, event.id, 'produced')
            self.assertEqual(self.trace()['criteria'][0]['classification'], 'unobserved')

    def test_followup_creation_adds_work_without_starting_or_rewriting_a_build(self):
        from agentos.work_product import WorkProduct
        self.build(extra_criterion=True)
        service = self.real_service()
        followup = self.trace()['verification_followup']
        missions = self.graph.mission_rows(limit=10)
        receipt = self.receipt()
        work = WorkProduct(service).create(text=followup['text'], repo_root=followup['repo_root'],
                                           actor=str(self.scope.principal))
        self.assertEqual(work['status'], 'note')
        self.assertEqual(self.graph.mission_rows(limit=10), missions)
        self.assertEqual(self.receipt(), receipt)
