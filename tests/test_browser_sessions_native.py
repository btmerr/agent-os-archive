"""Real contained Chromium with a disposable response/effect broker.

The trusted proof launcher may pass a qualified browser executable and bundle
before its environment is scrubbed. No owner profile, live URL or provider is
used; the browser's HTTPS requests are fulfilled by this local Python fixture.
"""
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest
from threading import Event
from urllib.parse import urlsplit

from agentos.browser_sessions import BrowserSessions, BrowserSessionError, BrowserRequestRefused
from agentos.visual_capture import _chromium_executable
from tests.test_browser_sessions import binding


HTML = b'''<!doctype html><meta name="viewport" content="width=device-width"><title>Request fixture</title>
<style>body{font:18px system-ui;margin:20px}input,button,a{display:block;margin:10px 0;padding:10px;max-width:90%}</style>
<h1>Request a result</h1><input aria-label="Request"><button id="save">Save</button><p id="result"></p>
<a href="/details">Details</a><a href="https://foreign.invalid/">Foreign</a><a href="/download">Download</a>
<button id="popup">Popup</button><button id="socket">Socket</button><button id="beacon">Beacon</button>
<script>
const input=document.querySelector('input');input.value=localStorage.getItem('request')||'';
save.onclick=async()=>{localStorage.setItem('request',input.value);const r=await fetch('/api/save',
 {method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({text:input.value})});
 document.querySelector('#result').innerText='Saved: '+(await r.json()).text;};
popup.onclick=()=>window.open('/details');socket.onclick=()=>new WebSocket('wss://foreign.invalid/socket');
beacon.onclick=()=>navigator.sendBeacon('/api/save','unexpected');
</script>'''


class BrowserSessionNativeTest(unittest.TestCase):
    resolver = staticmethod(_chromium_executable)
    artifact_root = None

    def setUp(self):
        self.temporary = TemporaryDirectory(prefix='browser-session-proof-')
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.bound = binding()
        self.current = dict(self.bound)
        self.commit = self.bound['serving_commit']
        self.requests, self.mutations, self.armed = [], [], set()
        self.unknown = False
        self.poll_started, self.poll_release = Event(), Event()
        self.addCleanup(self.poll_release.set)
        self.host = BrowserSessions(self.root, current_authority=lambda _: dict(self.current),
            request_authorizer=self.broker, browser_resolver=self.resolver, timeout=25)
        self.addCleanup(self.host.close_all)

    def broker(self, bound, action_id, request_id, method, url, headers, body):
        self.assertEqual(bound, self.bound)
        self.requests.append({'action_id': action_id, 'request_id': request_id, 'method': method,
                              'url': url, 'body': body})
        path = urlsplit(url).path
        response = {'status': 200, 'headers': {'content-type': 'text/html', 'x-agentos-commit': self.commit}, 'body': HTML}
        if method == 'POST':
            if action_id not in self.armed:
                raise BrowserRequestRefused('browser.native_action_not_authorized')
            self.armed.remove(action_id)
            self.mutations.append(json.loads(body))
            if self.unknown:
                raise TimeoutError('Fixture lost the response after its one mutation')
            response.update(headers={**response['headers'], 'content-type': 'application/json'}, body=body)
        elif path == '/details':
            response['body'] = b'<title>Result details</title><h1>Review the result</h1><a href="/">Return</a>'
        elif path == '/download':
            response['headers']['content-disposition'] = 'attachment; filename="forbidden.txt"'
        elif path == '/changing':
            response['body'] += b'<script>setTimeout(()=>document.querySelector("#save").textContent="Changed",300)</script>'
        elif path == '/polling':
            response['body'] += b'''<p data-agentos-observation-volatile="display" id="clock"></p><p id="poll-status"></p>
             <script>setInterval(()=>document.querySelector('#clock').textContent=String(Date.now()),20);
             fetch('/poll?wait=10').then(r=>document.querySelector('#poll-status').textContent='Poll '+r.status);</script>'''
        elif path == '/poll':
            self.poll_started.set()
            if not self.poll_release.wait(10):
                raise TimeoutError('Disposable long poll elapsed')
            raise TimeoutError('Disposable observational timeout')
        elif path == '/pages':
            response['body'] += b''.join(f'<button>Item {i}</button>'.encode() for i in range(80))
        return response

    def opened(self, width=1200, route='/'):
        view = self.host.open(self.bound, route, {'width': width, 'height': 844})
        self.session, self.observed = view['session_id'], view['observation']
        self.assertTrue(self.observed['containment']['applied'])
        self.assertEqual(self.observed['containment']['network'], 'denied')
        self.assertEqual(self.observed['screenshot']['sha256'],
                         hashlib.sha256(self.observed['screenshot']['data']).hexdigest())
        return view

    def control(self, name):
        return next(row['control_id'] for row in self.observed['controls']['rows'] if row['name'] == name)

    def act(self, identity, action):
        result = self.host.act(self.session, self.observed['observation_id'], self.observed['digest'], identity, action)
        self.observed = result['observation']
        return result

    def save_artifact(self, label):
        if self.artifact_root is not None:
            self.artifact_root.mkdir(parents=True, exist_ok=True)
            (self.artifact_root / (label + '.png')).write_bytes(self.observed['screenshot']['data'])

    def browser_identities(self):
        from agentos.runner.process import _process_identity, ProcessError
        identities = []
        for pid in self.host.sessions[self.session]['runtime_pids']:
            try:
                identities.append(_process_identity(pid))
            except ProcessError:
                pass
        self.assertGreater(len(identities), 1)
        return identities

    def assert_browser_reaped(self, identities):
        from agentos.runner.process import identity_still_matches
        from tests.support import wait_until
        self.assertTrue(wait_until(lambda: not any(identity_still_matches(row['pid'], row) for row in identities),
                                   describe='Owned browser/driver process survived session close'))

    def test_desktop_and_phone_input_navigation_back_forward_reentry(self):
        for width in (1200, 390):
            with self.subTest(width=width):
                self.opened(width)
                self.act('fill', {'type': 'fill', 'control_id': self.control('Request'), 'text': 'A complete result'})
                self.armed.add('save')
                receipt = self.act('save', {'type': 'click', 'control_id': self.control('Save')})['receipt']
                self.assertEqual(receipt['outcome'], 'observed')
                self.assertEqual(self.mutations[-1], {'text': 'A complete result'})
                self.assertTrue(any(row['method'] == 'POST' and row['path'] == '/api/save' for row in receipt['requests']))
                self.assertIn('Saved: A complete result', str(self.observed['dom']))
                self.save_artifact(str(width) + '-saved')
                self.act('details', {'type': 'click', 'control_id': self.control('Details')})
                self.assertTrue(self.observed['url'].endswith('/details'))
                self.act('back', {'type': 'back'})
                self.assertEqual(next(row['value'] for row in self.observed['controls']['rows'] if row['name'] == 'Request'), 'A complete result')
                self.act('forward', {'type': 'forward'})
                self.act('reentry', {'type': 'navigate', 'route': '/'})
                self.assertEqual(next(row['value'] for row in self.observed['controls']['rows'] if row['name'] == 'Request'), 'A complete result')
                self.assertGreater(self.observed['ax']['total'], 0)
                self.save_artifact(str(width) + '-reentry')
                process = self.host.sessions[self.session]['process']
                identities = self.browser_identities()
                root = self.host.sessions[self.session]['root']
                self.host.close(self.session)
                self.assertEqual(process.poll(), 0)
                self.assert_browser_reaped(identities)
                self.assertFalse(root.exists())
        self.assertEqual(len(self.mutations), 2)

    def test_stale_material_and_duplicate_actions_refuse_without_effect(self):
        self.opened(route='/changing')
        time.sleep(.5)
        with self.assertRaises(BrowserSessionError) as caught:
            self.act('stale', {'type': 'click', 'control_id': self.control('Save')})
        self.assertEqual(caught.exception.code, 'browser.control_stale')
        self.assertEqual(caught.exception.outcome, 'refused')
        self.assertEqual(self.mutations, [])
        self.observed = self.host.observe(self.session)
        self.act('fill', {'type': 'fill', 'control_id': self.control('Request'), 'text': 'Safe'})
        with self.assertRaises(BrowserSessionError) as caught:
            self.act('fill', {'type': 'fill', 'control_id': self.control('Request'), 'text': 'Replay'})
        self.assertEqual(caught.exception.code, 'browser.action_duplicate')

    def test_clock_and_pending_long_poll_do_not_block_normal_controls(self):
        self.opened(route='/polling')
        self.assertTrue(self.poll_started.wait(2))
        self.assertFalse(self.poll_release.is_set())
        self.act('fill', {'type': 'fill', 'control_id': self.control('Request'), 'text': 'While polling'})
        self.armed.add('save')
        self.act('save', {'type': 'click', 'control_id': self.control('Save')})
        self.assertFalse(self.poll_release.is_set(), 'An effect waited for the observational request')
        self.assertEqual(self.mutations, [{'text': 'While polling'}])
        self.assertTrue(any(row['url'].endswith('/poll?wait=10') for row in self.requests))
        self.poll_release.set()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            self.observed = self.host.observe(self.session)
            if 'Poll 503' in str(self.observed['dom']):
                break
        self.assertIn('Poll 503', str(self.observed['dom']))
        self.assertFalse(any(row['outcome'] == 'uncertain' for row in self.host.sessions[self.session]['requests']))

    def test_observation_pages_retain_exact_binding_and_control_identity(self):
        self.opened(route='/pages')
        first = self.observed['controls']
        self.assertGreater(first['total'], len(first['rows']))
        page = self.host.page(self.session, self.observed['observation_id'], 'controls', offset=first['next_offset'])
        self.assertEqual(page['digest'], self.observed['digest'])
        self.assertEqual(len(first['rows']) + len(page['rows']), first['total'])
        self.assertEqual(len({row['control_id'] for row in first['rows'] + page['rows']}), first['total'])

    def test_foreign_popup_download_websocket_and_unarmed_beacon_are_blocked(self):
        for label in ('Foreign', 'Popup', 'Download', 'Socket', 'Beacon'):
            with self.subTest(label=label):
                self.opened()
                with self.assertRaises(BrowserSessionError):
                    self.act('blocked', {'type': 'click', 'control_id': self.control(label)})
                self.host.close(self.session)
        self.assertEqual(self.mutations, [])
        self.assertTrue(all(urlsplit(row['url']).netloc == 'fixture.invalid' for row in self.requests))

    def test_authority_and_serving_commit_changes_do_not_produce_fresh_evidence(self):
        self.opened()
        count = len(self.requests)
        self.current['goal_digest'] = 'changed'
        with self.assertRaises(BrowserSessionError):
            self.host.observe(self.session)
        self.assertEqual(len(self.requests), count)
        self.current = dict(self.bound)
        self.commit = 'b' * 40
        with self.assertRaises(BrowserSessionError) as caught:
            self.act('reload', {'type': 'reload'})
        self.assertEqual(caught.exception.code, 'browser.serving_commit_changed')

    def test_unknown_post_result_is_not_replayed(self):
        self.opened()
        identities = self.browser_identities()
        self.act('fill', {'type': 'fill', 'control_id': self.control('Request'), 'text': 'Once'})
        self.armed.add('unknown')
        self.unknown = True
        with self.assertRaises(BrowserSessionError) as caught:
            self.act('unknown', {'type': 'click', 'control_id': self.control('Save')})
        self.assertEqual(caught.exception.outcome, 'uncertain')
        self.assertEqual(caught.exception.detail['receipt']['outcome'], 'uncertain')
        self.assert_browser_reaped(identities)
        with self.assertRaises(BrowserSessionError):
            self.act('unknown', {'type': 'click', 'control_id': self.control('Save')})
        self.assertEqual(self.mutations, [{'text': 'Once'}])


def prove(*, executable=None, bundle=None, artifact_root=None):
    if executable is not None:
        BrowserSessionNativeTest.resolver = staticmethod(lambda: (Path(executable), Path(bundle)))
    BrowserSessionNativeTest.artifact_root = Path(artifact_root) if artifact_root else None
    result = unittest.TextTestRunner(verbosity=2).run(unittest.defaultTestLoader.loadTestsFromTestCase(BrowserSessionNativeTest))
    if not result.wasSuccessful():
        raise AssertionError('Contained browser session proof failed')
    return {'cases': result.testsRun, 'real_browser': True, 'production_connected': False,
            'providers_invoked': False, 'desktop_width': 1200, 'phone_width': 390}
