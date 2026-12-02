"""Resident browser integration against actual handlers and disposable native state."""

from functools import partial
import json
from pathlib import Path
from threading import Event
import unittest
from unittest import mock

from agentos import brain_delegation
from agentos.brain_browser import BrowserRuntime
from agentos.browser_sessions import BrowserSessions
from agentos.storage import browser_jobs
from agentos.oracle.transport import OracleTurn
from agentos.visual_capture import _chromium_executable
from tests.support import wait_until
from tests.support_brain import proposal
from tests.test_browser_http_native import BrowserHTTPNativeTest


class ImageGuidedModel:
    """Provider-shaped fixture chooses only controls returned by the real page."""
    engine_id = 'codex'

    def __init__(self, case, intent, width):
        self.case, self.intent, self.width = case, intent, width
        self.calls, self.context, self.last = [], None, None
        self.session_id = None
        self.work_list_retries = 0
        self.completed = Event()

    def run_turn(self, **kwargs):
        launch = kwargs.pop('on_launch', None)
        if launch:
            launch()
        self.calls.append(kwargs)
        # Pixels belong to the observation supplied to THIS turn. A new turn
        # that carries no browser observation (the previous turn ran out of
        # sense budget while the Work page was still loading under load)
        # starts without one, and the model re-observes instead of expecting
        # an image for an observation the Brain never attached to this turn.
        observed_this_turn = False
        skip_remembered = False
        for line in kwargs['prompt'].splitlines():
            if line.startswith('Prior investigation observations'):
                # The resumed-turn context block replays earlier observation
                # text without pixels (brain_investigation.run); it is not an
                # observation supplied to this turn.
                skip_remembered = True
                continue
            if line.startswith('{') and '"state_digest"' in line and '"state"' in line:
                self.context = json.loads(line)
            elif line.startswith('[{') and '"sense"' in line:
                if skip_remembered:
                    skip_remembered = False
                    continue
                records = json.loads(line)
                if records[-1].get('sense', '').startswith('browser_'):
                    record = records[-1]
                    self.case.assertFalse(record.get('refused'), record)
                    try:
                        value = json.loads(record['output'])
                    except json.JSONDecodeError:
                        raise AssertionError({'invalid_browser_observation': record}) from None
                    if value.get('details'):
                        self.last = value
                        observed_this_turn = True
        if not observed_this_turn:
            self.last = None
        self.case.assertIsNotNone(self.context)
        if self.last is not None:
            images = kwargs.get('input_images')
            self.case.assertEqual(len(images or []), 1)
            self.case.assertTrue(images[0].data.startswith(b'\x89PNG\r\n\x1a\n'))
            self.case.assertEqual(images[0].source_id, self.last['event_id'])
        selected = self.choose()
        digest = self.context['state_digest']
        missions = [] if selected['action'] == 'sense' else [
            {**proposal('report_only', {'message': 'Retain the existing Build while observing the Work interface.'}),
             'mission_id': row['mission_id'], 'mission_version': row['version']}
            for row in self.context['state']['missions'] if row.get('attention_worthy')]
        return OracleTurn(self.engine_id, 'image-browser-fixture', json.dumps({
            'world_digest': digest, 'mission_actions': missions, 'actions': [selected]}), 1, '')

    def choose(self):
        if self.last is None:
            if self.session_id:
                return proposal('sense', {'sense': 'browser_observe', 'args': {'session_id': self.session_id}})
            return proposal('sense', {'sense': 'browser_open', 'args': {'mission_id': self.case.view['mission_id'],
                'relative_route': '/work', 'width': self.width, 'height': 844}})
        current = self.last
        self.session_id = current['session_id']
        # Every admitted gesture ends this model turn. The next model turn
        # observes again from current state instead of replaying a checkpoint.
        self.last = None
        rows = current['details']['controls']['rows']
        controls = {row['name']: row for row in rows}
        text = str(current['details']['dom'])
        if 'Work could not be created' in text:
            raise AssertionError(text)
        if 'Loading Work' in text or 'Repository for this Work' in controls and controls['Repository for this Work']['disabled']:
            self.last = current
            return proposal('sense', {'sense': 'browser_observe', 'args': {'session_id': current['session_id']}})
        if 'Work could not be loaded.' in text:
            self.case.assertEqual(self.work_list_retries, 0, 'The real Work list did not recover after retry: ' + text)
            self.work_list_retries += 1
            action = {'type': 'click', 'control_id': controls['Try again']['control_id']}
            native = None
        elif 'New Work' in controls:
            action = {'type': 'click', 'control_id': controls['New Work']['control_id']}
            native = None
        elif 'Describe what we are working on' in controls:
            field = controls['Describe what we are working on']
            native = None
            if field['value'] != self.intent['target']['text']:
                action = {'type': 'fill', 'control_id': field['control_id'], 'text': self.intent['target']['text']}
            else:
                self.case.assertNotIn('Work could not be loaded.', text)
                action = {'type': 'click', 'control_id': controls['Create']['control_id']}
                native = self.intent
                if self.case.artifact_root:
                    image = self.case.runtime.latest_image()
                    (self.case.artifact_root / f'brain-{self.width}-creation-before.png').write_bytes(image.data)
        else:
            raise AssertionError('Unexpected real Work controls: ' + str(rows))
        self.case.observed = current
        result = self.case.choice(action, native)
        result['target'].update(native_intent=native, authorization_id=None)
        if native is not None:
            result['target']['native_intent'] = {**native, 'target': {**native['target'], 'evidence_id': None}}
        return result


class BrainBrowserNativeTest(BrowserHTTPNativeTest):
    browser_resolver = staticmethod(_chromium_executable)
    artifact_root = None

    def setUp(self):
        super().setUp()
        self.install_runtime()
        self.completions = {}
        run = self.jobs._run
        def recorded(identity, claim):
            completed = self.completions.setdefault(identity, Event())
            try:
                return run(identity, claim)
            finally:
                completed.set()
        self.jobs._run = recorded

    def install_runtime(self):
        self.runtime = BrowserRuntime(self.brain, self.handler, 'https://fixture.invalid',
            host_factory=partial(BrowserSessions, browser_resolver=self.browser_resolver))
        self.brain._browser_runtime = self.runtime
        self.service._operator_browser_runtime = self.runtime
        self.addCleanup(self.runtime.close)
        self.http = []
        request = self.runtime.host.request_authorizer
        def observed_request(binding, action, identity, method, url, headers, body):
            result = request(binding, action, identity, method, url, headers, body)
            self.http.append({'method': method, 'url': url, 'status': result['status'],
                              'error': result['body'].decode(errors='replace')[:1000] if result['status'] >= 400 else None})
            return result
        self.runtime.host.request_authorizer = observed_request

    def opened(self, width=390):
        self.observed = self.runtime.read('browser_open', {'mission_id': self.view['mission_id'],
            'work_id': 'build-' + self.view['mission_id'], 'relative_route': '/work', 'width': width, 'height': 844})
        return self.observed

    def refreshed(self):
        self.observed = self.runtime.read('browser_observe', {'session_id': self.observed['session_id']})
        return self.observed

    def control(self, name):
        return next(row for row in self.observed['details']['controls']['rows'] if row['name'] == name)['control_id']

    def choice(self, action, intent=None):
        return proposal('browser_act', {'session_id': self.observed['session_id'],
            'observation_event_id': self.observed['event_id'], 'browser_action': action,
            **({'native_intent': intent} if intent is not None else {})})

    def admit(self, selected):
        return browser_jobs.admit(self.runtime, selected, source=self.brain._active_intent_node().id,
                                  world_digest=self.brain.sense()[1])

    def finished(self, result):
        identity = result['result']['job_id']
        wait_until(lambda: self.completions.setdefault(identity, Event()).is_set(),
                   describe='Real browser Job worker did not settle', evidence=lambda: self.jobs.get(identity))
        job = self.jobs.get(identity)
        self.assertIn(job['status'], {'done', 'error'}, job)
        if (job.get('result') or {}).get('observation'):
            self.observed = job['result']['observation']
        return job

    def gesture(self, action, intent=None):
        return self.finished(self.admit(self.choice(action, intent)))

    def test_real_work_page_opens_with_verified_image_and_real_control_metadata(self):
        value = self.opened()
        self.assertEqual(value['trust'], 'untrusted_observation')
        image = self.runtime.latest_image()
        self.assertEqual(image.source_id, value['event_id'])
        self.assertTrue(image.data.startswith(b'\x89PNG\r\n\x1a\n'))
        self.assertGreater(value['details']['controls']['total'], 0)
        if self.artifact_root:
            self.artifact_root.mkdir(parents=True, exist_ok=True)
            (self.artifact_root / 'brain-phone-open.png').write_bytes(image.data)

    def test_native_job_preserves_actual_local_gesture_and_duplicate_admission(self):
        self.opened()
        self.refreshed()
        selected = self.choice({'type': 'click', 'control_id': self.control('New Work')})
        with mock.patch.object(self.jobs, 'launch'):
            first, second = self.admit(selected), self.admit(selected)
        self.assertEqual(first['result']['job_id'], second['result']['job_id'])
        entered, release = Event(), Event()
        act = self.runtime.host.act
        def held(*args):
            entered.set()
            if not release.wait(300):
                raise AssertionError('Fixture failed to release browser action')
            return act(*args)
        with mock.patch.object(self.runtime.host, 'act', side_effect=held):
            self.jobs.launch(first['result']['job_id'])
            try:
                wait_until(entered.is_set, describe='Browser worker did not enter gesture')
                self.assertEqual(self.admit(selected)['result']['job_id'], first['result']['job_id'])
                self.assertEqual(self.brain.sense()[0]['browser_jobs'][0]['status'], 'running')
                goal = self.brain._active_intent_node()
                source = self.brain._event('operator_brain.decision', {
                    'standing_intent_id': goal.id, 'state_digest': self.brain.sense()[1]}, goal.id)
                report = self.brain._execute(proposal(), source=source.id)
                self.assertEqual(report['status'], 'reported')
            finally:
                release.set()
            done = self.finished(first)
        self.assertEqual(done['status'], 'done', done)
        expected_jobs = 1
        if done['result']['status'] == 'refused':
            # The actual Work page may finish an in-flight read while the
            # deliberate test hold lets Brain do unrelated work. Its old
            # material must refuse; a new observation permits a new choice.
            self.assertEqual(done['result']['code'], 'browser.control_stale', done)
            self.assertFalse(done['result']['effect'])
            self.assertEqual(done['result']['receipt']['requests'], [])
            self.refreshed()
            done = self.gesture({'type': 'click', 'control_id': self.control('New Work')})
            expected_jobs += 1
        self.assertEqual(done['result']['status'], 'observed', done)
        self.assertFalse(done['result']['effect'])
        self.assertIn('Close', [row['name'] for row in self.observed['details']['controls']['rows']])
        self.assertEqual(len(self.jobs.snapshot()), expected_jobs)
        self.assertEqual(done['request']['actor'], str(self.scope.principal))
        self.assertEqual(done['request']['delegated_by'], 'operator-brain')
        self.assertFalse([row for row in self.graph.events_matching(kind='operator_brain.action')
                          if row.payload.get('action') != 'report_only'])
        field = self.control('Describe what we are working on')
        multiline = self.gesture({'type': 'fill', 'control_id': field, 'text': 'Keep\nall text'})
        self.assertEqual(multiline['result']['code'], 'browser.input_single_line_required')
        self.assertEqual(self.observed['event_id'], done['result']['observation']['event_id'])
        self.assertEqual(self.gesture({'type': 'fill', 'control_id': field, 'text': 'No mutation authority'})['status'], 'done')
        unarmed = self.gesture({'type': 'click', 'control_id': self.control('Create')})
        self.assertEqual(unarmed['result']['status'], 'refused', unarmed)
        self.assertFalse(unarmed['result']['effect'])
        self.assertFalse([row for row in self.graph.events_matching(kind='operator_brain.action')
                          if row.payload.get('action') != 'report_only'])

    def test_stale_and_foreign_observations_pause_and_restart_cannot_replay_a_gesture(self):
        from agentos.browser_sessions import BrowserSessionError
        self.opened()
        self.refreshed()
        selected = self.choice({'type': 'click', 'control_id': self.control('New Work')})
        from agentos.storage.project_graph import ProjectGraph
        hidden = ProjectGraph(self.database, self.scope, self.private, blobs=self.graph.blobs).put_node('Event',
            dict(self.graph.require(self.observed['event_id']).payload), {'creator': self.brain.actor})
        foreign = {**selected, 'target': {**selected['target'], 'observation_event_id': hidden.id}}
        with self.assertRaisesRegex(BrowserSessionError, 'observation_stale'):
            self.admit(foreign)
        self.refreshed()
        with self.assertRaisesRegex(BrowserSessionError, 'observation_stale'):
            self.admit(selected)
        selected = self.choice({'type': 'click', 'control_id': self.control('New Work')})
        with mock.patch.object(self.jobs, 'launch'):
            accepted = self.admit(selected)
        before = sum(row['method'] == 'POST' for row in self.http)
        image = self.runtime.latest_image()
        self.brain.conversational_intent('/pause')
        self.assertIsNone(self.runtime.latest_image())
        self.assertEqual(self.brain.sense()[0]['browser_jobs'], [])
        with self.assertRaises(Exception):
            self.runtime._evidence().input_image(image.source_id, binding=self.binding)
        self.jobs.launch(accepted['result']['job_id'])
        paused = self.finished(accepted)
        self.assertEqual(paused['status'], 'done', paused)
        self.assertFalse(paused['result']['effect'])
        self.assertEqual(sum(row['method'] == 'POST' for row in self.http), before)
        self.brain.conversational_intent('/resume')
        self.refreshed()
        with mock.patch.object(self.jobs, 'launch'):
            accepted = self.admit(self.choice({'type': 'click', 'control_id': self.control('New Work')}))
        self.runtime.close()
        self.jobs.launch(accepted['result']['job_id'])
        restarted = self.finished(accepted)
        self.assertEqual(restarted['result']['code'], 'browser.session_reopen_required')
        self.assertFalse(restarted['result']['effect'])

    def test_revoked_grant_changed_build_and_private_image_are_refused(self):
        from agentos.browser_evidence import BrowserEvidence
        grant = self.grant_maintenance()
        self.opened()
        self.refreshed()
        image = self.runtime.latest_image()
        binding = self.runtime.sessions[self.observed['session_id']]['binding']
        with self.assertRaises(Exception):
            BrowserEvidence(self.reader_graph(self.private), actor=self.brain.actor,
                current_authority=lambda value: value).input_image(image.source_id, binding=binding)
        intent = {'action': 'reply', 'target': {'conversation_id': self.view['conversation_id'],
                                               'message': 'Retain the accepted requirements.'}}
        with mock.patch.object(self.jobs, 'launch'):
            accepted = self.admit(self.choice({'type': 'click', 'control_id': self.control('New Work')}, intent))
        self.brain.conversational_intent('/revoke-maintenance ' + grant)
        self.jobs.launch(accepted['result']['job_id'])
        done = self.finished(accepted)
        self.assertEqual(done['status'], 'done', done)
        self.assertFalse(done['result']['effect'])
        self.assertFalse(any(row['method'] == 'POST' for row in self.http))
        self.handler.route_deps.served_build['commit'] = 'b' * 40
        with self.assertRaises(Exception):
            self.refreshed()
        self.assertIsNone(self.runtime.latest_image())
        self.assertEqual(len(self.brain.sense()[0]['browser_jobs']), 1)
        self.brain.nudge('A different Goal covering the same Mission ' + self.view['mission_id'])
        self.assertEqual(self.brain.sense()[0]['browser_jobs'], [])
        self.assertEqual(len(self.jobs.snapshot()), 1, 'Historical Jobs remain in native storage')
        self.brain.conversational_intent('/pause')
        self.assertEqual(self.brain.sense()[0]['browser_jobs'], [])

    def test_lost_native_job_lease_refuses_before_browser_request(self):
        self.opened()
        self.refreshed()
        actual = self.runtime.host.act
        def lose_lease(*args):
            event = self.graph.require(args[3])
            identity = event.payload['job_id']
            job = self.jobs.store.get(self.scope, self.project, identity)
            self.jobs.store.finish(self.scope, self.project, identity, job['claim_token'],
                                   error_code='worker_outcome_unknown')
            return actual(*args)
        with mock.patch.object(self.runtime.host, 'act', side_effect=lose_lease):
            result = self.finished(self.admit(self.choice({'type': 'click', 'control_id': self.control('New Work')})))
        self.assertEqual(result['status'], 'error', result)
        self.assertEqual(result['error']['code'], 'worker_outcome_unknown')
        self.assertFalse(any(row['method'] == 'POST' for row in self.http))
        self.assertFalse(self.runtime.host.sessions[self.observed['session_id']]['actions'])
        with self.assertRaisesRegex(Exception, 'browser_outcome_unsettled'):
            self.jobs.reconcile_job(result['job_id'], expected_version=result['version'])

    def test_unknown_gesture_blocks_same_intent_across_sessions_and_generic_retries(self):
        from agentos.browser_sessions import BrowserSessionError
        intent = self.derived_intent()
        self.opened()
        self.refreshed()
        selected = self.choice({'type': 'click', 'control_id': self.control('New Work')}, intent)
        with mock.patch.object(self.runtime.host, 'act', side_effect=BrowserSessionError('browser.worker_lost', outcome='uncertain')):
            unknown = self.finished(self.admit(selected))
        self.assertEqual(unknown['status'], 'error', unknown)
        self.assertEqual(unknown['error']['code'], 'worker_outcome_unknown')
        with self.assertRaisesRegex(Exception, 'browser_requires_fresh_observation'):
            self.jobs.retry(unknown['job_id'])
        with self.assertRaisesRegex(Exception, 'browser_outcome_unsettled'):
            self.jobs.reconcile_job(unknown['job_id'], expected_version=unknown['version'])
        self.opened(1200)
        self.refreshed()
        with self.assertRaisesRegex(Exception, 'browser_prior_outcome_unsettled'):
            self.admit(self.choice({'type': 'click', 'control_id': self.control('New Work')}, intent))
        self.assertFalse(any(row['method'] == 'POST' for row in self.http))
        self.assertEqual(len(self.jobs.snapshot()), 1)

    def derived_intent(self):
        self.brain.nudge('Complete Mission ' + self.view['mission_id'] +
            '\n## Budget\nderived_ideas 1\n## Derivation paths\nREADME.md')
        self.delegate_goal()
        goal = self.brain._active_intent_node()
        evidence = self.brain._event('operator_brain.goal_acceptance', {'signal': 'failed',
            'standing_intent_id': goal.id, 'repo_root': self.brain.repo_root})
        text = ('Document the controlled offline result in README.md. ' * 4 +
            '\n## Evidence\n' + evidence.id + '\n## Writable paths\nREADME.md')
        return {'action': 'create_work', 'target': {'text': text, 'engine': 'codex', 'evidence_id': evidence.id}}

    def test_resident_image_guided_model_uses_actual_work_handler_once_on_phone(self):
        self.resident_creation(390, interrupt_finish=True)

    def test_resident_image_guided_model_uses_actual_work_handler_once_on_desktop(self):
        self.resident_creation(1200)

    def resident_creation(self, width, *, interrupt_finish=False):
        from agentos.brain_driver import BrainDriver
        self.ordinary_work_goal()
        intent = {'action': 'create_work', 'target': {'text': 'Document the controlled offline result in README.md.', 'engine': 'codex'}}
        model = ImageGuidedModel(self, intent, width)
        self.brain.transport_name = 'codex'
        self.brain._configured_transport = 'codex'
        self.service.transports['codex'] = model
        driver = BrainDriver(self.brain, interval=.05, startup_check=lambda: True)
        # Observe each admitted Job's real worker completion before allowing
        # the fixture driver to request its next model turn.
        record = driver._record
        completed, release = Event(), Event()
        results = []
        def tracked(value):
            record(value)
            results.append(value)
            if self.artifact_root:
                (self.artifact_root / 'resident-progress.json').write_text(json.dumps(results, indent=2))
            jobs = [row for row in self.jobs.snapshot() if row['kind'] == 'browser_act']
            for job in jobs:
                if job['status'] not in {'done', 'error'}:
                    wait_until(lambda: self.completions.setdefault(job['job_id'], Event()).is_set(),
                               describe='Browser action did not settle', evidence=lambda: self.jobs.get(job['job_id']))
            if (any(self.jobs.get(job['job_id'])['status'] == 'error' for job in jobs)
                    or any(row['method'] == 'POST' and row['status'] >= 400 for row in self.http)):
                completed.set()
                release.wait(300)
            effects = self.graph.events_matching(kind='operator_brain.action')
            if any(row.payload.get('browser_action_id') for row in effects):
                completed.set()
                release.wait(300)
            elif value.get('status') in {'retryable', 'correctable', 'failed'}:
                completed.set()
                release.wait(300)
        interrupted = []
        finish = self.jobs.store.finish
        def recorded_finish(*args, **kwargs):
            if interrupt_finish and (kwargs.get('result') or {}).get('native_effect') and not interrupted:
                interrupted.append(args[2])
                raise RuntimeError('Fixture interruption after recorded native effect before Job result')
            return finish(*args, **kwargs)
        # Worker and facade share native semantics but have distinct stores.
        with mock.patch.object(driver, '_record', side_effect=tracked), \
                mock.patch.object(self.jobs.worker.jobs, 'finish', side_effect=recorded_finish):
            driver.start()
            try:
                wait_until(completed.is_set, describe='Resident image-directed creation did not finish',
                           evidence=lambda: {'driver': driver.last(), 'results': results})
            finally:
                driver.stop(); release.set(); driver.join(10)
        self.assertFalse(driver.is_alive())
        actions = [row for row in self.graph.events_matching(kind='operator_brain.action')
                   if row.payload.get('browser_action_id')]
        self.assertEqual(len(actions), 1, {'results': results,
            'feedback': [dict(row.payload) for row in self.graph.events_with_kind_prefix(kind_prefix='operator_brain.turn_feedback')],
            'calls': len(model.calls), 'http': self.http})
        self.assertTrue(brain_delegation.audit_delegated_effect(self.graph, actions[0]))
        self.assertEqual(actions[0].payload['action'], 'submit_idea')
        self.assertEqual(len([row for row in self.graph.nodes_of_type('Idea')
                              if intent['target']['text'] in row.payload.get('text', '')]), 1)
        self.assertTrue(any(call.get('input_images') for call in model.calls))
        self.assertEqual(model.work_list_retries, 1, 'The real cold Work-list recovery control was not exercised')
        self.assertTrue(any(call.get('thread_id') == 'image-browser-fixture' and call.get('input_images') for call in model.calls))
        if interrupt_finish:
            self.assertEqual(len(interrupted), 1)
            unknown = self.jobs.get(interrupted[0])
            self.assertEqual(unknown['status'], 'error', unknown)
            self.brain.conversational_intent('/pause')
            requests = len(self.http)
            reconciled = self.jobs.reconcile_job(unknown['job_id'], expected_version=unknown['version'])
            self.assertEqual(reconciled['result']['native_effect']['event_id'], actions[0].id)
            self.assertEqual(len(self.http), requests, 'Reconciliation must never replay HTTP')
            self.brain.conversational_intent('/resume')
        self.assertTrue(all(row['status'] == 'done' for row in self.jobs.snapshot()))
        work = actions[0].payload['result']['work_id']
        # Stopping the resident driver retires its browser ownership. A new
        # generation reopens the committed Work; it replays no old gesture.
        from agentos.brain import OperatorBrain
        old_goal = self.brain._active_intent_node()
        self.assertTrue(self.runtime.closed)
        self.brain = OperatorBrain(self.service, self.repo, jobs=self.jobs, transport='codex')
        self.assertEqual(self.brain._active_intent_node().digest, old_goal.digest)
        self.install_runtime()
        after = self.runtime.read('browser_open', {'work_id': work,
            'relative_route': '/work#/work/' + work, 'width': width, 'height': 844})
        self.assertEqual(after['trust'], 'untrusted_observation')
        session = after['session_id']
        def rendered():
            nonlocal after
            after = self.runtime.read('browser_observe', {'session_id': session})
            return intent['target']['text'] in str(after['details']['dom'])
        wait_until(rendered, describe='Created native Work did not render', evidence=lambda: after['details'])
        if self.artifact_root:
            (self.artifact_root / f'brain-{width}-creation-after.png').write_bytes(self.runtime.latest_image().data)


def load_tests(_loader, _tests, _pattern):
    return unittest.TestSuite(BrainBrowserNativeTest(name) for name in BrainBrowserNativeTest.__dict__ if name.startswith('test_'))
