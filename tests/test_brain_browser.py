"""Portable browser runtime boundaries; no browser or native service launch."""

from threading import RLock
from types import SimpleNamespace
import unittest
from unittest.mock import Mock
from unittest.mock import patch

from agentos.brain_browser import normalize_target, job_projection
from agentos.brain_driver import close_runtime
from tests import test_brain_tools as tools_fixture
from tests.native_case import NativeCase, refuse_sqlite_graph
from tests.support_brain import Service, proposal
from tests.test_oracle_images import image, png


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


class BrainBrowserRuntimeTest(unittest.TestCase):
    def test_final_runtime_shutdown_closes_owned_browsers_before_native_services(self):
        calls = []
        browser = SimpleNamespace(close=lambda: calls.append('browser'))
        brain = SimpleNamespace(_browser_runtime=browser)
        driver = Mock(ident=1)
        driver.is_alive.return_value = False
        driver.stop.side_effect = lambda: calls.append('driver_stop')
        driver.join.side_effect = lambda **_kwargs: calls.append('driver_join')
        service = SimpleNamespace(notifier=SimpleNamespace(close=lambda: calls.append('notifier')),
                                  graph=SimpleNamespace(close=lambda: calls.append('graph')))
        jobs = SimpleNamespace(close=lambda: calls.append('jobs'))
        runtime = SimpleNamespace(_lock=RLock(), assistant=None, operator=brain,
            assistant_driver=None, operator_driver=driver, _retiring_drivers=[],
            _native_bindings={'fixture': (service, jobs)})
        close_runtime(runtime)
        self.assertEqual(calls, ['driver_stop', 'driver_join', 'browser', 'jobs', 'notifier', 'graph'])

    def test_browser_jobs_remain_explicitly_pending_and_do_not_look_like_planning_outcomes(self):
        normal, browsers = job_projection([{'job_id': 'planning', 'kind': 'reply'},
            {'job_id': 'browser', 'kind': 'browser_act', 'status': 'running', 'version': 4}])
        self.assertEqual([row['job_id'] for row in normal], ['planning'])
        self.assertEqual(browsers[0]['status'], 'running')
        self.assertNotIn('merged', browsers[0])
        self.assertEqual(normalize_target('browser_act', {'session_id': 's', 'native_intent': None}), {'session_id': 's'})

    def test_nullable_strict_native_targets_use_canonical_defaults(self):
        for action, fields, expected in (
                ('create_work', {'text': 'Keep this exact text', 'engine': 'codex', 'evidence_id': None},
                 {'text': 'Keep this exact text', 'engine': 'codex'}),
                ('plan_queued', {'idea_id': 'I', 'engine': 'codex', 'execution_engine': None, 'review_engine': None},
                 {'idea_id': 'I', 'engine': 'codex'})):
            result = normalize_target('browser_act', {'session_id': 's', 'authorization_id': None,
                'native_intent': {'action': action, 'target': fields}})
            self.assertEqual(result['native_intent']['target'], expected)
            self.assertNotIn('authorization_id', result)


class BrowserObservationImageTest(NativeCase):
    setUp = tools_fixture.BrainToolsTest.setUp

    def fixture(self, *, resumed=False):
        from agentos.brain import OperatorBrain
        from agentos.brain_browser import BrowserRuntime
        transport = tools_fixture.ContextSessionTransport()
        brain = OperatorBrain(Service(self.graph, {'claude': transport}), self.repo)
        brain.nudge('Inspect the existing browser observations.')
        binding = {'goal_id': brain._active_intent_node().id}
        events = [self.graph.put_node('Event', {'binding': binding, 'session_id': label,
                  'observation_id': 'page-' + label, 'digest': 'digest-' + label}, {'creator': brain.actor})
                  for label in ('A', 'B')]
        images = {event.id: image(png(index + 1), source=event.id) for index, event in enumerate(events)}
        runtime = BrowserRuntime.__new__(BrowserRuntime)
        runtime.brain, runtime.closed, runtime.lock = brain, False, RLock()
        runtime.current_binding = lambda value: value
        runtime.sessions = {event.payload['session_id']: {'binding': binding, 'closed': False, 'pending': set(),
                            'last': {'event_id': event.id}} for event in events}
        runtime.sessions_view = lambda: []
        runtime.close = Mock()
        runtime._evidence = lambda graph=None: SimpleNamespace(load=Mock(),
            input_image=lambda identity, **_kwargs: images[identity])
        runtime.host = SimpleNamespace(page=Mock(return_value={'observation_id': 'page-A',
            'digest': 'digest-A', 'rows': [{'control_id': 'control-A'}], 'kind': 'controls', 'total': 1, 'next_offset': None}))
        runtime.latest_image = Mock(return_value=images[events[1].id])
        brain._browser_runtime = runtime
        read = proposal('sense', {'sense': 'browser_page', 'args': {'session_id': 'A',
            'observation_event_id': events[0].id, 'kind': 'controls'}})
        transport.responses.append(read)
        if resumed:
            (self.repo / 'next.txt').write_text('A separate read after the saved page.')
            transport.responses.append(proposal('continue_investigation', {'sense': 'read_file', 'args': {'path': 'next.txt'}}))
        transport.responses.append(proposal())
        return brain, transport, runtime, events

    def assert_image_a(self, call, event):
        self.assertEqual([item.source_id for item in call.get('input_images', ())], [event.id])
        self.assertIn('"session_id": "A"', call['prompt'])
        self.assertIn('"observation_id": "page-A"', call['prompt'])
        self.assertIn('"digest": "digest-A"', call['prompt'])

    def test_paged_controls_attach_their_image_instead_of_another_sessions_newest_image(self):
        brain, transport, runtime, events = self.fixture()
        self.assertEqual(brain.step()['status'], 'reported')
        self.assertNotIn('input_images', transport.calls[0])
        self.assert_image_a(transport.calls[-1], events[0])
        self.assertIn('control-A', transport.calls[-1]['prompt'])
        self.assertNotEqual(transport.calls[-1]['input_images'][0].sha256,
                            runtime.latest_image.return_value.sha256)
        runtime.latest_image.assert_not_called()

    def test_saved_investigation_keeps_exact_image_mapping_after_newer_observation(self):
        from agentos import policy
        brain, transport, runtime, events = self.fixture(resumed=True)
        original = policy.get_int
        with patch.object(policy, 'get_int', side_effect=lambda name: 1 if name == 'limits.sense_requests' else original(name)):
            self.assertEqual(brain.run_progress_turn()['status'], 'investigating')
            self.assertEqual(brain.run_progress_turn()['status'], 'reported')
        self.assert_image_a(transport.calls[-1], events[0])
        self.assertIn('Prior investigation observations', transport.calls[-1]['prompt'])
        runtime.latest_image.assert_not_called()
