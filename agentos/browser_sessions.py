"""Persistent contained browser observation; native effects remain broker-owned.

Page content is evidence, never authority. The worker has a fresh private
profile and no credentials. Every HTTP response comes from the caller's
broker; Chromium cannot directly reach the deployed service.
"""

from __future__ import annotations

import base64
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
import hashlib
import json
import os
from pathlib import Path
import re
import queue
import select
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid
from urllib.parse import urlsplit

from .flight_recorder import redact
from .ids import content_digest
from .visual_capture import _chromium_executable

FIELDS = frozenset({'goal_id', 'goal_digest', 'project_id', 'principal_id', 'work_id',
                    'mission_id', 'canonical_origin', 'serving_commit'})
MAX_PACKET = 16 * 1024 * 1024
MAX_BODY = 4 * 1024 * 1024
MAX_REQUEST_BODY = 1_000_000  # Existing native JSON transport ceiling; broker checks the configured limit.
PAGE_SIZE = 50


class BrowserSessionError(RuntimeError):
    def __init__(self, code, detail=None, *, outcome='refused'):
        self.code, self.detail, self.outcome = code, detail, outcome
        super().__init__(code)


class BrowserRequestRefused(BrowserSessionError):
    """Broker refusal before sending a request; never use for unknown effects."""
    browser_request_outcome = 'refused'


def _binding(value):
    if not isinstance(value, dict) or set(value) != FIELDS:
        raise BrowserSessionError('browser.binding_invalid')
    required = FIELDS - {'work_id', 'mission_id'}
    if any(not isinstance(value[key], str) or not value[key] for key in required):
        raise BrowserSessionError('browser.binding_invalid')
    if any(value[key] is not None and (not isinstance(value[key], str) or not value[key])
           for key in ('work_id', 'mission_id')) or not (value['work_id'] or value['mission_id']):
        raise BrowserSessionError('browser.binding_invalid')
    origin = urlsplit(value['canonical_origin'])
    if (origin.scheme not in {'http', 'https'} or not origin.hostname or origin.username or origin.password
            or origin.path or origin.query or origin.fragment
            or not re.fullmatch('[0-9a-f]{40}', value['serving_commit'])):
        raise BrowserSessionError('browser.binding_invalid')
    return dict(value)


def _route(origin, value):
    if not isinstance(value, str) or not value.startswith('/') or value.startswith('//') or len(value) > 2000:
        raise BrowserSessionError('browser.route_invalid')
    parsed = urlsplit(value)
    if parsed.scheme or parsed.netloc or '\\' in value or any(ord(c) < 32 for c in value):
        raise BrowserSessionError('browser.route_invalid')
    return origin + value


def _viewport(value):
    if (not isinstance(value, dict) or set(value) != {'width', 'height'}
            or any(type(value[k]) is not int for k in value)
            or not 320 <= value['width'] <= 1920 or not 320 <= value['height'] <= 1440):
        raise BrowserSessionError('browser.viewport_invalid')
    return dict(value)


def _action(value):
    if not isinstance(value, dict):
        raise BrowserSessionError('browser.action_invalid')
    kinds = {'navigate': {'route'}, 'click': {'control_id'}, 'fill': {'control_id', 'text'},
             'select': {'control_id', 'value'}, 'check': {'control_id', 'checked'},
             'press': {'control_id', 'key'}, 'scroll': {'x', 'y'}, 'back': set(),
             'forward': set(), 'reload': set()}
    kind = value.get('type')
    if kind not in kinds or set(value) != {'type', *kinds[kind]}:
        raise BrowserSessionError('browser.action_invalid')
    if 'control_id' in value and not re.fullmatch('c[0-9]{1,5}', str(value['control_id'])):
        raise BrowserSessionError('browser.control_invalid')
    if kind in {'fill', 'select'} and (not isinstance(value.get('text', value.get('value')), str)
            or len(value.get('text', value.get('value')).encode()) > MAX_REQUEST_BODY):
        raise BrowserSessionError('browser.action_invalid')
    if kind == 'press' and value['key'] not in {'Enter', 'Tab', 'Escape', 'Space', 'ArrowDown', 'ArrowUp', 'ArrowLeft', 'ArrowRight'}:
        raise BrowserSessionError('browser.action_invalid')
    if kind == 'check' and type(value['checked']) is not bool:
        raise BrowserSessionError('browser.action_invalid')
    if kind == 'scroll' and any(type(value[k]) is not int or abs(value[k]) > 2000 for k in ('x', 'y')):
        raise BrowserSessionError('browser.action_invalid')
    return dict(value)


def _launch(root, executable, bundle):
    from .runner import verify
    code_root = Path(__file__).resolve().parents[1]
    python = verify._resolve_executable(sys.executable, code_root)
    worker_argv = [python, '-I', '-B', '-c', WORKER, str(executable)]
    if sys.platform.startswith('linux'):
        from .runner import linux_sandbox
        if not linux_sandbox.probe()[0]:
            raise BrowserSessionError('browser.containment_unavailable')
        root = root.resolve()
        state_root = root.parents[1]
        masked_roots = ['/data']
        if not state_root.is_relative_to('/data'):
            masked_roots.append(str(state_root))
        argv = linux_sandbox.contained_argv(worker_argv, worktree=root, run_dir=root, network=False)
        # Hide the core volume before restoring only this session. Refuse if
        # the helper's mount order no longer supports that boundary.
        mounts = (['--ro-bind', '/', '/'], ['--tmpfs', '/tmp'],
                  ['--bind', str(root), str(root)])
        indices = [next((i for i in range(len(argv) - len(mount) + 1)
                         if argv[i:i + len(mount)] == mount), -1) for mount in mounts]
        if not 0 <= indices[0] < indices[1] < indices[2]:
            raise BrowserSessionError('browser.containment_unavailable')
        argv[indices[2]:indices[2]] = [part for path in masked_roots for part in ('--tmpfs', path)]
        containment = {'provider': 'bubblewrap', 'available': True, 'network': False,
                       'masked_roots': masked_roots}
        user_base = None
    else:
        user_base, dependencies = verify._command_dependencies(python, code_root)
        files, reads, literals = verify._loadable_runtime_resources(dependencies)
        profile, containment = verify._containment_profile(worktree=code_root, scratch=root, network=False,
            dependency_roots=(*dependencies, *files), extra_read_roots=(bundle,),
            runtime_read_roots=reads, runtime_read_literals=literals)
        if containment['provider'] != 'seatbelt' or not containment['available']:
            raise BrowserSessionError('browser.containment_unavailable')
        verify._compile_seatbelt_profile(profile)
        verify._require_host_seatbelt_compile(profile, label='persistent browser profile')
        profile_path = root / 'browser.sbpl'
        profile_path.write_text(profile)
        argv = [verify._configured_wrapper('seatbelt'), '-f', str(profile_path), *worker_argv]
    env = verify._child_env(root, python_user_base=user_base, worktree=code_root,
                           additions={'MAC_CHROMIUM_TMPDIR': str(root)})
    stderr = verify._CappedCapture(root / 'worker.stderr', limit=64000)
    try:
        process = subprocess.Popen(argv, cwd=code_root,
            env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=stderr.write_fd,
            start_new_session=True, bufsize=0)
    except BaseException:
        stderr.close_parent_writer()
        stderr.finish()
        raise
    stderr.close_parent_writer()
    stderr.start()
    process._browser_stderr_capture = stderr
    return process, containment


class BrowserSessions:
    def __init__(self, state_root, *, current_authority=None, request_authorizer=None, read_authority=None,
                 browser_resolver=_chromium_executable, launcher=_launch, timeout=30):
        if type(timeout) not in (int, float) or not 1 <= timeout <= 60:
            raise BrowserSessionError('browser.timeout_invalid')
        self.root = Path(state_root) / 'browser-sessions'
        self.current_authority, self.request_authorizer = current_authority, request_authorizer
        self.read_authority = read_authority
        self.browser_resolver, self.launcher, self.timeout = browser_resolver, launcher, timeout
        self.sessions = {}
        self.lock = threading.RLock()
        self.read_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix='browser-read')
        self.effect_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix='browser-effect')

    def _authority(self, session, *, read_only=False):
        if session.get('invalidated'):
            raise BrowserSessionError(session['invalidated'])
        try:
            authority = self.read_authority if read_only and self.read_authority is not None else self.current_authority
            current = authority(dict(session['binding'])) if authority else None
        except Exception:
            raise BrowserSessionError('browser.authority_refused') from None
        if current != session['binding']:
            raise BrowserSessionError('browser.authority_changed')

    def open(self, binding, relative_route, viewport):
        binding, viewport = _binding(binding), _viewport(viewport)
        url = _route(binding['canonical_origin'], relative_route)
        if self.request_authorizer is None:
            raise BrowserSessionError('browser.request_broker_required')
        session = {'binding': binding, 'lock': threading.RLock(), 'actions': {}, 'observation': None,
                   'requests': [], 'buffer': b'', 'sequence': 0, 'action_id': None, 'closed': False,
                   'write_lock': threading.Lock(), 'results': queue.Queue(), 'contexts': {},
                   'io_stop': threading.Event(), 'request_slots': threading.BoundedSemaphore(32)}
        self._authority(session)
        executable, bundle = self.browser_resolver()
        identity = uuid.uuid4().hex
        root = self.root / identity
        root.mkdir(parents=True, mode=0o700)
        for name in ('state', 'cache'):
            (root / name).mkdir(mode=0o700)
        session.update(id=identity, root=root)
        try:
            session['process'], session['containment'] = self.launcher(root, executable, bundle)
            with self.lock:
                self.sessions[identity] = session
            session['reader'] = threading.Thread(target=self._pump, args=(session,), daemon=True)
            session['reader'].start()
            result = self._command(session, {'type': 'open', 'url': url, 'viewport': viewport,
                                             'origin': binding['canonical_origin'],
                                             'timeout_ms': int(self.timeout * 1000)})
            session['containment']['applied'] = True
            return {'session_id': identity, 'observation': self._observation(session, result)}
        except BaseException:
            self._close(session, keep_records=True)
            raise

    def _session(self, identity):
        with self.lock:
            session = self.sessions.get(identity)
        if session is None or session['closed']:
            raise BrowserSessionError('browser.session_closed')
        return session

    def observe(self, identity):
        session = self._session(identity)
        with session['lock']:
            return self._observation(session, self._command(session, {'type': 'observe'}))

    def page(self, identity, observation_id, kind, *, offset=0, limit=PAGE_SIZE):
        session = self._session(identity)
        with session['lock']:
            self._authority(session)
            observed = session['observation']
            if observed is None or observed['observation_id'] != observation_id:
                raise BrowserSessionError('browser.observation_stale')
            if kind not in {'dom', 'ax', 'console', 'controls'} or type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= PAGE_SIZE:
                raise BrowserSessionError('browser.page_invalid')
            rows = session['pages'][kind]
            return {'observation_id': observation_id, 'digest': observed['digest'], 'kind': kind,
                    'rows': rows[offset:offset + limit], 'total': len(rows),
                    'next_offset': offset + limit if offset + limit < len(rows) else None}

    def act(self, identity, observation_id, digest, action_id, action):
        session = self._session(identity)
        action = _action(action)
        if not isinstance(action_id, str) or not re.fullmatch('[A-Za-z0-9:_-]{1,160}', action_id):
            raise BrowserSessionError('browser.action_id_invalid')
        with session['lock']:
            self._authority(session)
            if action_id in session['actions']:
                prior = session['actions'][action_id]
                raise BrowserSessionError('browser.action_duplicate', prior,
                    outcome='uncertain' if prior['outcome'] in {'pending', 'uncertain'} else 'refused')
            observed = session['observation']
            if observed is None or observed['observation_id'] != observation_id or observed['digest'] != digest:
                raise BrowserSessionError('browser.observation_stale')
            if action['type'] == 'fill':
                row = next((row for row in session['material']['controls']
                            if row['control_id'] == action['control_id']), None)
                if row is None:
                    raise BrowserSessionError('browser.control_missing')
                if row['tag'] == 'input' and any(char in action['text'] for char in '\r\n'):
                    raise BrowserSessionError('browser.input_single_line_required')
                if row['max_length'] is not None and row['max_length'] >= 0 and len(action['text'].encode('utf-16-le')) // 2 > row['max_length']:
                    raise BrowserSessionError('browser.input_limit')
            if action['type'] == 'navigate':
                action = {**action, 'url': _route(session['binding']['canonical_origin'], action.pop('route'))}
            receipt = {'action_id': action_id, 'session_id': identity, 'binding': dict(session['binding']),
                       'observation_id': observation_id, 'digest': digest, 'action_digest': content_digest(action),
                       'outcome': 'pending', 'requests': []}
            session['actions'][action_id] = receipt
            self._save(session)
            session['action_id'], session['requests'] = action_id, []
            try:
                result = self._command(session, {'type': 'act', 'expected_material': session['material'], 'action': action})
                receipt['outcome'] = 'observed'
                fresh = self._observation(session, result)
            except BaseException as error:
                receipt['outcome'] = ('refused' if isinstance(error, BrowserSessionError)
                    and error.outcome == 'refused' and not any(row['outcome'] == 'uncertain'
                        or (row['outcome'] == 'response' and row['method'] not in {'GET', 'HEAD', 'OPTIONS'})
                        for row in session['requests']) else 'uncertain')
                receipt['code'] = str(getattr(error, 'code', 'browser.action_interrupted'))
                if isinstance(error, BrowserSessionError):
                    error.outcome = receipt['outcome']
                    error.detail = {'receipt': receipt}
                raise
            finally:
                receipt['requests'] = list(session['requests'])
                session['action_id'] = None
                self._save(session)
            return {'receipt': dict(receipt), 'observation': fresh}

    def _save(self, session):
        path = session['root'] / 'actions.json'
        temporary = path.with_suffix('.tmp')
        temporary.write_text(json.dumps(session['actions'], sort_keys=True))
        temporary.replace(path)

    def _read(self, session, deadline):
        while b'\n' not in session['buffer']:
            if len(session['buffer']) > MAX_PACKET:
                raise BrowserSessionError('browser.worker_output_limit', outcome='uncertain')
            if time.monotonic() >= deadline:
                raise TimeoutError()
            ready, _, _ = select.select([session['process'].stdout], [], [], max(0, deadline - time.monotonic()))
            if not ready:
                raise TimeoutError()
            chunk = os.read(session['process'].stdout.fileno(), 65536)
            if not chunk:
                raise BrowserSessionError('browser.worker_exited', outcome='uncertain')
            session['buffer'] += chunk
        line, session['buffer'] = session['buffer'].split(b'\n', 1)
        if len(line) > MAX_PACKET:
            raise BrowserSessionError('browser.worker_output_limit', outcome='uncertain')
        return json.loads(line)

    def _write(self, session, value):
        data = memoryview(json.dumps(value, separators=(',', ':')).encode() + b'\n')
        if len(data) > MAX_PACKET:
            raise BrowserSessionError('browser.protocol_limit', outcome='uncertain')
        with session['write_lock']:
            while data:
                data = data[os.write(session['process'].stdin.fileno(), data):]

    def _pump(self, session):
        while not session['io_stop'].is_set():
            try:
                packet = self._read(session, time.monotonic() + .2)
            except TimeoutError:
                continue
            except BaseException:
                session['results'].put({'sequence': session['sequence'], 'kind': 'result',
                    'error': 'browser.worker_exited', 'outcome': 'uncertain'})
                return
            if packet.get('kind') != 'request':
                session['results'].put(packet)
                continue
            context = session['contexts'].get(packet.get('sequence'))
            action_id, inherited = context if context else (None, copy_context())
            if not session['request_slots'].acquire(blocking=False):
                self._write(session, {'kind': 'response', 'request_id': packet['request_id'],
                    'error': 'browser.request_capacity', 'outcome': 'refused'})
                continue
            pool = self.read_pool if packet['request']['method'] in {'GET', 'HEAD', 'OPTIONS'} else self.effect_pool
            future = pool.submit(inherited.copy().run, self._request, session, packet, action_id, session['requests'])
            future.add_done_callback(lambda _done, slots=session['request_slots']: slots.release())

    def _command(self, session, command):
        self._authority(session)
        session['sequence'] += 1
        sequence = session['sequence']
        session['contexts'][sequence] = (session['action_id'], copy_context())
        self._write(session, {'sequence': sequence, **command})
        deadline = time.monotonic() + self.timeout
        try:
            while time.monotonic() < deadline:
                try:
                    packet = session['results'].get(timeout=max(.01, deadline - time.monotonic()))
                except queue.Empty:
                    raise BrowserSessionError('browser.worker_timeout', outcome='uncertain') from None
                if packet.get('sequence') != sequence:
                    raise BrowserSessionError('browser.protocol_mismatch', outcome='uncertain')
                self._authority(session)
                if packet.get('kind') != 'result':
                    raise BrowserSessionError('browser.protocol_mismatch', outcome='uncertain')
                if packet.get('error'):
                    raise BrowserSessionError(packet['error'], outcome=packet.get('outcome', 'uncertain'))
                return packet['observation']
            raise BrowserSessionError('browser.worker_timeout', outcome='uncertain')
        except BaseException as error:
            if session.get('invalidated') or not isinstance(error, BrowserSessionError) or error.outcome != 'refused':
                self._close(session, keep_records=True)
            raise
        finally:
            session['contexts'].pop(sequence, None)

    def _request(self, session, packet, action_id, records):
        request = packet['request']
        read_only = request.get('method') in {'GET', 'HEAD', 'OPTIONS'}
        action_id = None if read_only else action_id
        identity = uuid.uuid4().hex
        record = {'request_id': identity, 'action_id': action_id,
                  'method': request.get('method'), 'path': urlsplit(request.get('url', '')).path,
                  'outcome': 'pending'}
        records.append(record)
        sent = False
        try:
            if session['closed']:
                raise BrowserRequestRefused('browser.session_closed')
            self._authority(session, read_only=read_only)
            target = urlsplit(request['url'])
            if (len(request['url']) > 8000 or target.username or target.password
                    or target.scheme not in {'http', 'https'}
                    or target.scheme + '://' + target.netloc != session['binding']['canonical_origin']):
                raise BrowserRequestRefused('browser.foreign_origin')
            if len(json.dumps(request['headers']).encode()) > 32000:
                raise BrowserRequestRefused('browser.request_too_large')
            body = base64.b64decode(request.get('body', ''), validate=True)
            if len(body) > MAX_REQUEST_BODY:
                raise BrowserRequestRefused('browser.request_too_large')
            sent = True
            response = self.request_authorizer(dict(session['binding']), action_id, identity,
                request['method'], request['url'], dict(request['headers']), body)
            headers = {str(k).lower(): str(v) for k, v in response['headers'].items()}
            commit = headers.get('x-agentos-commit')
            if (commit is not None and commit != session['binding']['serving_commit']) or (request['document'] and commit is None):
                session['invalidated'] = 'browser.serving_commit_changed'
                raise BrowserSessionError('browser.serving_commit_changed', outcome='uncertain')
            if 'attachment' in headers.get('content-disposition', '').lower():
                raise BrowserRequestRefused('browser.download_refused')
            if any(key in headers for key in ('set-cookie', 'authorization', 'proxy-authorization')):
                raise BrowserRequestRefused('browser.response_credentials_refused')
            if type(response['status']) is not int or not 100 <= response['status'] <= 599 or not isinstance(response['body'], bytes) or len(response['body']) > MAX_BODY:
                raise BrowserSessionError('browser.broker_response_invalid', outcome='uncertain')
            self._authority(session, read_only=read_only)
            record.update(outcome='response', status=response['status'])
            self._write(session, {'kind': 'response', 'request_id': packet['request_id'],
                'status': response['status'], 'headers': headers,
                'body': base64.b64encode(response['body']).decode()})
        except BaseException as error:
            if sent and not session.get('invalidated') and request.get('method') in {'GET', 'HEAD', 'OPTIONS'} and not request.get('document'):
                record.update(outcome='read_error', code='browser.read_unavailable')
                self._write(session, {'kind': 'response', 'request_id': packet['request_id'],
                    'status': 503, 'headers': {'content-type': 'application/json'},
                    'body': base64.b64encode(b'{"error":"browser.read_unavailable"}').decode()})
                return
            record.update(outcome='refused' if not sent or getattr(error, 'browser_request_outcome', None) == 'refused' else 'uncertain',
                          code=str(getattr(error, 'code', 'browser.request_unknown')))
            self._write(session, {'kind': 'response', 'request_id': packet['request_id'],
                'error': record['code'], 'outcome': record['outcome']})

    def _observation(self, session, raw):
        session['runtime_pids'] = raw.get('runtime_pids', [])
        material = raw['material']
        target = urlsplit(raw['url'])
        if target.scheme + '://' + target.netloc != session['binding']['canonical_origin']:
            raise BrowserSessionError('browser.origin_changed')
        screenshot = base64.b64decode(raw['screenshot'], validate=True)
        if not screenshot.startswith(b'\x89PNG\r\n\x1a\n') or len(screenshot) > MAX_BODY:
            raise BrowserSessionError('browser.screenshot_invalid')
        pages = {key: raw[key] for key in ('dom', 'ax', 'console', 'controls')}
        pages['controls'] = [{**row, **{key: row[key][:limit] for key, limit in (('name', 600), ('value', 4000))},
            'name_chars': len(row['name']), 'name_truncated': len(row['name']) > 600,
            'value_chars': len(row['value']), 'value_truncated': len(row['value']) > 4000,
            'value_sha256': hashlib.sha256(row['value'].encode()).hexdigest()}
            for row in pages['controls']]
        pages = json.loads(redact(json.dumps(pages)))
        observed = {'session_id': session['id'], 'observation_id': uuid.uuid4().hex,
            'binding': dict(session['binding']), 'url': raw['url'], 'digest': content_digest(material),
            'content_is_untrusted': True,
            'screenshot': {'data': screenshot, 'mime_type': 'image/png', 'sha256': hashlib.sha256(screenshot).hexdigest()},
            'browser_version': raw['browser_version'], 'containment': dict(session['containment']),
            **{key: {'rows': rows[:PAGE_SIZE], 'total': len(rows),
                     'next_offset': PAGE_SIZE if len(rows) > PAGE_SIZE else None,
                     **({'omitted_count': raw.get('console_omitted', 0)} if key == 'console' else {})}
               for key, rows in pages.items()}}
        session.update(observation=observed, pages=pages, material=material)
        return observed

    def close(self, identity):
        with self.lock:
            session = self.sessions.get(identity)
        if session is None:
            raise BrowserSessionError('browser.session_closed')
        with session['lock']:
            self._close(session)
        return {'session_id': identity, 'closed': True}

    def close_all(self):
        for identity in list(self.sessions):
            self.close(identity)
        self.read_pool.shutdown(wait=True, cancel_futures=True)
        self.effect_pool.shutdown(wait=True, cancel_futures=True)

    def _close(self, session, *, keep_records=False):
        session['closed'] = True
        process = session.get('process')
        if process is not None:
            if process.stdin and not process.stdin.closed:
                process.stdin.close()
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGTERM)
                try:
                    process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    os.killpg(process.pid, signal.SIGKILL)
                    process.wait(timeout=3)
            if process.stdout and not process.stdout.closed:
                process.stdout.close()
            capture = getattr(process, '_browser_stderr_capture', None)
            if capture is not None:
                capture.finish()
        session['io_stop'].set()
        reader = session.get('reader')
        if reader is not None and reader is not threading.current_thread():
            reader.join(timeout=1)
        if session.get('root') and session['root'].exists():
            if keep_records:
                for path in session['root'].iterdir():
                    if path.name not in {'actions.json', 'worker.stderr'}:
                        try:
                            shutil.rmtree(path) if path.is_dir() else path.unlink()
                        except FileNotFoundError:
                            pass  # Playwright may finish its own private-profile removal concurrently.
            else:
                shutil.rmtree(session['root'])


WORKER = r'''
import asyncio, base64, json, os, sys, uuid
from playwright.async_api import async_playwright

def send(value):
    print(json.dumps(value,separators=(',',':')),flush=True)

selector='button,a[href],input:not([type=hidden]),textarea,select,summary,[role=button],[role=link],[role=textbox],[role=checkbox],[role=menuitem],[contenteditable=true]'
extract=r"""selector => {
 const visible=e=>{const r=e.getBoundingClientRect();return !!(r.width&&r.height)&&getComputedStyle(e).visibility!=='hidden'};
 const parts=[],volatile=new Set();
 const walker=document.createTreeWalker(document.body,NodeFilter.SHOW_TEXT);
 while(walker.nextNode()){
  const n=walker.currentNode,e=n.parentElement;
  if(!e||e.closest('script,style,noscript,template,[hidden],[aria-hidden=true]')||!visible(e))continue;
  const v=e.closest('[data-agentos-observation-volatile="display"]');
  // Explicit display-only volatility never hides an interactive control.
  if(v&&!v.matches(selector)&&!v.querySelector(selector)){
   if(!volatile.has(v)){parts.push('[volatile display]');volatile.add(v)}
  }else if(n.textContent.trim())parts.push(n.textContent.trim());
 }
 const text=parts.join('\n');
 if(text.length>100000)throw Error('browser.observation_limit');
 const nodes=Array.from(document.querySelectorAll(selector));
 const controls=nodes.map((e,index)=>({index,control_id:'c'+index,tag:e.tagName.toLowerCase(),
  role:e.getAttribute('role'),name:(e.getAttribute('aria-label')||e.labels?.[0]?.innerText||e.innerText||e.getAttribute('placeholder')||''),
  input_type:e.getAttribute('type'),disabled:!!e.disabled,checked:!!e.checked,
  max_length:typeof e.maxLength==='number'?e.maxLength:null,
  value:e.type==='password'?'[redacted]':String(e.value||''),href:e.getAttribute('href')})).filter(c=>visible(nodes[c.index]));
 return {url:location.href,title:document.title,scroll:[scrollX,scrollY],viewport:[innerWidth,innerHeight],text,controls};
}"""

async def main():
 reader=asyncio.StreamReader(limit=16*1024*1024+1)
 await asyncio.get_running_loop().connect_read_pipe(lambda:asyncio.StreamReaderProtocol(reader),sys.stdin.buffer)
 pending={};failures={};console=[];console_count=0;active_sequence=0;task=None;context=None;page=None;cdp=None
 def log(value):
  nonlocal console_count
  console_count+=1;console.append(value)
  if len(console)>200:del console[:-200]
 def refused(sequence,code):
  failures.setdefault(sequence,[]).append({'error':code,'outcome':'refused'});log({'type':'policy','text':code})
 async with async_playwright() as playwright:
  browser=await playwright.chromium.launch(executable_path=sys.argv[1],headless=True,
    args=['--disable-background-networking','--disable-component-update','--disable-sync'])
  browser_cdp=await browser.new_browser_cdp_session()
  async def route(handler):
   request=handler.request;request_id=uuid.uuid4().hex;sequence=active_sequence
   future=asyncio.get_running_loop().create_future()
   pending[request_id]=(future,request.method,sequence)
   send({'sequence':sequence,'kind':'request','request_id':request_id,'request':{
    'method':request.method,'url':request.url,'headers':request.headers,
    'body':base64.b64encode(request.post_data_buffer or b'').decode(),'document':request.resource_type=='document'}})
   try:
    reply=await future
    if reply.get('error'):
     failures.setdefault(sequence,[]).append(reply)
     await handler.abort('blockedbyclient')
    else:await handler.fulfill(status=reply['status'],headers=reply['headers'],body=base64.b64decode(reply['body']))
   except asyncio.CancelledError:pass
   finally:pending.pop(request_id,None)
  async def websocket(ws):
   refused(active_sequence,'browser.websocket_refused')
   # Never connect. The async close runs after the routing handler returns.
   asyncio.create_task(ws.close(code=1000,reason='Native broker required'))
  async def popup(opened):
   refused(active_sequence,'browser.popup_refused');await opened.close()
  async def download(item):
   refused(active_sequence,'browser.download_refused');await item.cancel()
  async def material():return await page.evaluate(extract,selector)
  async def observe():
   await page.wait_for_timeout(30)
   for _ in range(3):
    before=await material()
    ax=(await cdp.send('Accessibility.getFullAXTree'))['nodes']
    if len(ax)>10000 or len(before['controls'])>2000:raise RuntimeError('browser.observation_limit')
    screenshot=await page.screenshot(type='png')
    if before==await material():
     processes=(await browser_cdp.send('SystemInfo.getProcessInfo'))['processInfo']
     return {'material':before,'url':page.url,'controls':before['controls'],
      'runtime_pids':[int(row['id']) for row in processes]+[playwright._impl_obj._connection._transport._proc.pid],
      'dom':[{'text':line} for line in before['text'].splitlines()],
      'ax':ax,'console':list(console),'console_omitted':console_count-len(console),
      'screenshot':base64.b64encode(screenshot).decode(),'browser_version':browser.version}
   raise RuntimeError('browser.page_unstable')
  async def run(command):
   nonlocal active_sequence,context,page,cdp
   sequence=command['sequence'];active_sequence=sequence;failures[sequence]=[]
   try:
    if command['type']=='open':
     if context is not None:raise RuntimeError('browser.protocol_mismatch')
     context=await browser.new_context(viewport=command['viewport'],service_workers='block',accept_downloads=False)
     await context.route('**/*',route)
     await context.route_web_socket('**/*',websocket)
     page=await context.new_page()
     context.on('page',popup);page.on('download',download)
     page.on('console',lambda msg:log({'type':msg.type,'text':msg.text[:2000]}))
     page.on('pageerror',lambda error:log({'type':'pageerror','text':str(error)[:2000]}))
     page.set_default_timeout(command['timeout_ms'])
     cdp=await context.new_cdp_session(page)
     await cdp.send('Network.enable')
     await cdp.send('Network.setBlockedURLs',{'urls':['file:*','data:*','blob:*','ftp:*']})
     await page.goto(command['url'],wait_until='domcontentloaded')
    elif command['type']=='act':
     if await material()!=command['expected_material']:
      send({'sequence':sequence,'kind':'result','error':'browser.control_stale','outcome':'refused'});return
     action=command['action'];kind=action['type'];control=None
     if 'control_id' in action:
      row=next((r for r in command['expected_material']['controls'] if r['control_id']==action['control_id']),None)
      if row is None:raise RuntimeError('browser.control_missing')
      control=page.locator(selector).nth(row['index'])
     if kind=='navigate':await page.goto(action['url'],wait_until='domcontentloaded')
     elif kind=='back':await page.go_back(wait_until='domcontentloaded')
     elif kind=='forward':await page.go_forward(wait_until='domcontentloaded')
     elif kind=='reload':await page.reload(wait_until='domcontentloaded')
     elif kind=='click':await control.click()
     elif kind=='fill':
      if row['max_length'] is not None and row['max_length']>=0 and len(action['text'].encode('utf-16-le'))//2>row['max_length']:
       raise RuntimeError('browser.input_limit')
      await control.fill(action['text'])
      if await control.input_value()!=action['text']:raise RuntimeError('browser.input_not_preserved')
     elif kind=='select':await control.select_option(action['value'])
     elif kind=='check':await control.set_checked(action['checked'])
     elif kind=='press':await control.press(action['key'])
     elif kind=='scroll':await page.mouse.wheel(action['x'],action['y'])
    await asyncio.sleep(.03)
    # Long observational reads stay live across commands. Every effectful
    # request caused by this command must settle before its receipt is sent.
    while any(method not in {'GET','HEAD','OPTIONS'} and seq==sequence for _,method,seq in pending.values()):
     await asyncio.sleep(.01)
    observed=await observe()
    if failures[sequence]:raise RuntimeError(failures[sequence][0]['error'])
    send({'sequence':sequence,'kind':'result','observation':observed})
   except asyncio.CancelledError:pass
   except Exception as error:
    failed=failures.get(sequence,[])
    code=failed[0]['error'] if failed else (str(error) if str(error).startswith('browser.') else 'browser.interaction_failed')
    outcome='refused' if failed and all(r.get('outcome')=='refused' for r in failed) else 'uncertain'
    send({'sequence':sequence,'kind':'result','error':code,'outcome':outcome})
   finally:active_sequence=0;failures.pop(sequence,None)
  try:
   while True:
    line=await reader.readline()
    if not line:break
    if len(line)>16*1024*1024:raise RuntimeError('browser.protocol_limit')
    value=json.loads(line)
    if value.get('kind')=='response':
     item=pending.get(value.get('request_id'))
     if item and not item[0].done():item[0].set_result(value)
    elif task is None or task.done():task=asyncio.create_task(run(value))
    else:raise RuntimeError('browser.protocol_mismatch')
  finally:
   if task is not None:task.cancel();await asyncio.gather(task,return_exceptions=True)
   for future,_,_ in list(pending.values()):future.cancel()
   await browser.close()
try:asyncio.run(main())
except Exception:send({'sequence':0,'kind':'result','error':'browser.worker_failed','outcome':'uncertain'})
'''
