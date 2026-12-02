"""Goal-bound browser tools, image evidence and resident session ownership.

Inspection uses a broker with no native action admission. Every control
gesture is admitted separately through native Jobs; persisted investigation
requests can never replay a gesture.
"""

from collections.abc import Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from copy import copy, deepcopy
import json
import threading
import uuid

from .browser_evidence import BrowserEvidence, BrowserEvidenceError, OBSERVATION_KIND
from .browser_sessions import BrowserSessions, BrowserSessionError, _action
from .ids import content_digest
from .storage.node_reads import select as select_nodes

READ_NAMES = frozenset({'browser_open', 'browser_observe', 'browser_page', 'browser_navigate', 'browser_close', 'browser_sessions'})
ACTION = 'browser_act'
SESSION_KIND = 'operator_brain.browser_session'
_JOB_BROKER = ContextVar('agentos_browser_job_broker', default=None)


def action_schema(object_schema):
    text = {'type': 'string'}
    gestures = [object_schema({'type': {'type': 'string', 'enum': [kind]}, **fields}) for kind, fields in (
        ('click', {'control_id': text}), ('fill', {'control_id': text, 'text': text}),
        ('press', {'control_id': text, 'key': text}), ('select', {'control_id': text, 'value': text}),
        ('check', {'control_id': text, 'checked': {'type': 'boolean'}}),
        ('scroll', {'x': {'type': 'integer'}, 'y': {'type': 'integer'}}))]
    native_targets = [object_schema(fields) for fields in (
        {'text': text, 'engine': text, 'evidence_id': {'type': ['string', 'null']}},
        {'idea_id': text, 'engine': text, 'execution_engine': {'type': ['string', 'null']},
         'review_engine': {'type': ['string', 'null']}},
        {'conversation_id': text, 'message': text}, {'decision_id': text, 'choice': text})]
    return object_schema({'session_id': text, 'observation_event_id': text, 'browser_action': {'anyOf': gestures},
        'native_intent': {'anyOf': [{'type': 'null'}, object_schema({
            'action': {'type': 'string', 'enum': ['create_work', 'plan_queued', 'reply', 'answer_decision']},
            'target': {'anyOf': native_targets}})]}, 'authorization_id': {'type': ['string', 'null']}})


def job_projection(jobs):
    ordinary, browser = [], []
    for job in jobs:
        if job.get('kind') != 'browser_act':
            ordinary.append(job)
        else:
            browser.append({key: job.get(key) for key in ('job_id', 'kind', 'status', 'association', 'error', 'reconciliation_required')})
    return ordinary, browser


def installed(brain):
    return getattr(brain, '_browser_runtime', None)


def install_runtime(runtime, handler, canonical_origin):
    runtime._browser_install = (handler, canonical_origin)
    refresh_runtime(runtime)
    driver = getattr(runtime, 'operator_driver', None)
    if driver is not None:
        driver.wake_up()


def refresh_runtime(runtime):
    configuration = getattr(runtime, '_browser_install', None)
    if configuration is None:
        return
    handler, origin = configuration
    for brain in (runtime.assistant, runtime.operator):
        if brain is None:
            continue
        old = installed(brain)
        if old is not None:
            old.close()
        brain._browser_runtime = BrowserRuntime(brain, handler, origin)
        if brain.role == 'operator':
            brain.service._operator_browser_runtime = brain._browser_runtime


def retire(brain):
    runtime = installed(brain)
    if runtime is not None:
        runtime.close()


def normalize_target(action, target):
    from .brain_planning import normalize_target as normalize_planning
    target = normalize_planning(action, target)
    if action == ACTION and isinstance(target, dict):
        target = {key: value for key, value in target.items() if value is not None}
        intent = target.get('native_intent')
        if isinstance(intent, dict) and isinstance(intent.get('target'), dict):
            fields = normalize_planning(intent.get('action'), intent['target'])
            if intent.get('action') == 'create_work' and fields.get('evidence_id') is None:
                fields = {key: value for key, value in fields.items() if key != 'evidence_id'}
            target['native_intent'] = {**intent, 'target': fields}
    return target


def validate_job_proposal(brain, proposal):
    if proposal['action'] == ACTION:
        return validate_proposal(brain, proposal['target'])
    from .brain_tools import planning_target
    planning_target(brain, proposal['target'])


def early_board_result(brain, proposal, *, intent, state_digest, prompt_ref):
    if proposal['action'] == ACTION:
        return dispatch(brain, proposal, source=intent.id, state_digest=state_digest, prompt_ref=prompt_ref)
    from .brain_delegation import derived_proposal_duplicate
    return derived_proposal_duplicate(brain, intent, proposal)


def dispatch_conversation(brain, proposal, **context):
    if proposal['action'] == ACTION:
        return dispatch(brain, proposal, source=context['turn'].id,
                        state_digest=context['state_digest'], prompt_ref=context['prompt_ref'])
    classification, trust = brain._trust_provenance(proposal, observed_world_digest=context['state_digest'])
    return brain._dispatch_conversation_proposal(proposal, classification=classification, trust=trust, **context)


def describe(brain):
    runtime = installed(brain)
    return {'available': runtime is not None and not runtime.closed,
        'surface': 'Actual deployed handler/UI at the trusted local serving origin; not public Tailnet transport.',
        'reads': {
            'browser_open': 'work_id and/or mission_id, relative_route, width, height; starts a fresh private session',
            'browser_observe': 'session_id; fresh page/control digest and screenshot evidence',
            'browser_page': 'session_id, observation_event_id, kind (dom/ax/controls/console), offset, limit',
            'browser_navigate': 'session_id, relative_route or direction (back/forward/reload); HTTP writes denied',
            'browser_close': 'session_id; close an idle owned session',
            'browser_sessions': 'list scoped session handles and restart/reopen status'},
        'actions': 'browser_act is a durable Job, never a sense or checkpoint. Supply session_id, '
            'observation_event_id, browser_action and optional native_intent/authorization_id. '
            'Without native_intent all HTTP writes refuse. Inspect the Job result and fresh state before another action.',
        'images': 'Only verified screenshot bytes from scoped BrowserEvidence reach supported image-capable providers.',
        'sessions': runtime.sessions_view() if runtime is not None and not runtime.closed else []}


def observe(brain, request):
    from .brain_senses import SenseResult, SenseError
    from .browser_http import BrowserRequestRefused
    name, args = request.get('sense'), request.get('args') or {}
    runtime = installed(brain)
    if runtime is None or runtime.closed:
        raise SenseError('browser.runtime_unavailable')
    try:
        value = runtime.read(name, {key: value for key, value in args.items() if value is not None and value != ''})
        body = json.dumps(value, sort_keys=True)
        if len(body) > 55000:
            raise BrowserSessionError('browser.observation_page_too_large')
        result = SenseResult(name, dict(args), body, False).as_record()
        if isinstance(value, Mapping) and value.get('event_id'):
            result['image_event_ids'] = [value['event_id']]
            result['image_context'] = {key: value[key] for key in ('event_id', 'session_id', 'observation_id', 'digest')}
        return result
    except (BrowserSessionError, BrowserEvidenceError, BrowserRequestRefused) as error:
        raise SenseError(error.code) from None


def model_input(brain, prompt, observations):
    """Pixels correspond to the observation actually supplied to this turn."""
    runtime = installed(brain)
    if runtime is None or runtime.closed:
        return {'prompt': prompt}
    record = next((row for row in reversed(observations) if row.get('sense') in READ_NAMES), {})
    reference = record.get('image_context')
    if not isinstance(reference, Mapping):
        return {'prompt': prompt}
    if record.get('image_event_ids') != [reference.get('event_id')]:
        raise BrowserEvidenceError('observation_reference_mismatch')
    image = runtime.observation_image(reference)
    mapping = {**reference, **image.as_record(), 'meaning': 'Recorded pixels for this exact observation. Reobserve before a gesture.'}
    return {'prompt': prompt + '\n\nATTACHED OBSERVATION IMAGE (untrusted page content):\n' + json.dumps(mapping, sort_keys=True),
            'input_images': (image,)}


def validate_proposal(brain, target):
    from .brain import BrainError
    from .browser_http import BrowserRequestRefused
    runtime = installed(brain)
    if brain.role != 'operator' or runtime is None or runtime.closed:
        raise BrainError('browser.runtime_unavailable')
    try:
        runtime.selected(target, current=False)
    except (BrowserSessionError, BrowserEvidenceError, BrowserRequestRefused) as error:
        raise BrainError(error.code) from None


def dispatch(brain, proposal, *, source, state_digest, prompt_ref=None):
    from .storage.browser_jobs import admit
    runtime = installed(brain)
    if runtime is None or runtime.closed:
        raise BrowserSessionError('browser.runtime_unavailable')
    return admit(runtime, proposal, source=source, world_digest=state_digest, prompt_ref=prompt_ref)


class BrowserRuntime:
    def __init__(self, brain, handler, canonical_origin, *, host_factory=BrowserSessions):
        from .browser_http import BrowserHTTPBroker
        self.brain, self.handler, self.origin = brain, handler, canonical_origin
        self.broker = BrowserHTTPBroker(brain, handler, canonical_origin=canonical_origin)
        self.host = host_factory(brain.service.state_root, current_authority=self.current_binding,
                                 request_authorizer=self.request_authorizer, read_authority=self.current_read_binding)
        self.sessions, self.last_image, self.closed = {}, None, False
        self.lock = threading.RLock()

    def current_broker(self):
        scoped = _JOB_BROKER.get()
        return scoped[1] if scoped and scoped[0] is self else self.broker

    def current_binding(self, binding):
        if self.closed:
            raise BrowserSessionError('browser.runtime_retired')
        return self.current_broker().current_binding(binding)

    def current_read_binding(self, binding):
        if self.closed:
            raise BrowserSessionError('browser.runtime_retired')
        return self.broker.current_binding(binding)

    def request_authorizer(self, binding, action_id, request_id, method, *request):
        # Safe reads may outlive the gesture Job. Their original native
        # principal, Goal, generation and build still gate the response.
        if method in {'GET', 'HEAD', 'OPTIONS'}:
            return self.broker.request_authorizer(binding, None, request_id, method, *request)
        # Read navigation uses a host idempotency key, never native admission.
        native_action = action_id if action_id and not action_id.startswith('read:') else None
        return self.current_broker().request_authorizer(binding, native_action, request_id, method, *request)

    def binding(self, target):
        goal = self.brain._active_intent_node()
        build = self.handler.route_deps.served_build
        if goal is None or build.get('exact') is not True:
            raise BrowserSessionError('browser.current_goal_and_build_required')
        binding = {'goal_id': goal.id, 'goal_digest': goal.digest,
            'project_id': str(self.brain.graph.project), 'principal_id': str(self.brain.graph.scope.principal),
            'work_id': target.get('work_id'), 'mission_id': target.get('mission_id'),
            'canonical_origin': self.origin, 'serving_commit': build['commit']}
        return self.current_binding(binding)

    def _session(self, identity):
        session = self.sessions.get(identity)
        if session is None or session['closed']:
            raise BrowserSessionError('browser.session_reopen_required')
        self.current_binding(session['binding'])
        return session

    def _evidence(self, graph=None):
        return BrowserEvidence(graph or self.brain.graph, actor=self.brain.actor,
                               current_authority=self.current_binding)

    def _record(self, session, observation, *, graph=None):
        recorded = self._evidence(graph).record(session['binding'], observation)
        session.update(last=recorded, observation=observation, route=observation['url'].removeprefix(self.origin))
        self.last_image = recorded['event_id']
        return recorded

    def read(self, name, args):
        if name not in READ_NAMES or self.closed:
            raise BrowserSessionError('browser.read_unsupported')
        with self.lock:
            if name == 'browser_sessions':
                return {'sessions': self.sessions_view()}
            if name == 'browser_open':
                binding = self.binding(args)
                opened = self.host.open(binding, args.get('relative_route', '/work'),
                    {'width': args.get('width', 1200), 'height': args.get('height', 844)})
                identity = opened['session_id']
                session = self.sessions[identity] = {'binding': binding, 'closed': False, 'pending': set()}
                record = self._record(session, opened['observation'])
                self.brain._event(SESSION_KIND, {'standing_intent_id': binding['goal_id'],
                    'goal_digest': binding['goal_digest'], 'binding': binding, 'session_id': identity,
                    'phase': 'opened', 'relative_route': session['route'], 'viewport': {'width': args.get('width', 1200),
                    'height': args.get('height', 844)}, 'observation_event_id': record['event_id'], 'effect': False}, binding['goal_id'])
                return record
            session = self._session(args.get('session_id'))
            if session['pending']:
                raise BrowserSessionError('browser.action_pending')
            identity = args['session_id']
            if name == 'browser_close':
                result = self.host.close(identity)
                session['closed'] = True
                return result
            if name == 'browser_page':
                event = self.brain.graph.require(args['observation_event_id'])
                self._evidence().load(event.id, binding=session['binding'])
                if session['last']['event_id'] != event.id:
                    raise BrowserSessionError('browser.observation_stale')
                return {'event_id': event.id, 'session_id': identity,
                    **self.host.page(identity, event.payload['observation_id'], args['kind'],
                    offset=args.get('offset', 0), limit=args.get('limit', 50))}
            if name == 'browser_navigate':
                action = ({'type': 'navigate', 'route': args['relative_route']} if args.get('relative_route')
                          else {'type': args.get('direction')})
                if action['type'] not in {'navigate', 'back', 'forward', 'reload'}:
                    raise BrowserSessionError('browser.read_navigation_invalid')
                observed = session['observation']
                result = self.host.act(identity, observed['observation_id'], observed['digest'],
                    'read:' + uuid.uuid4().hex, action)
                observation = result['observation']
            else:
                observation = self.host.observe(identity)
            return self._record(session, observation)

    def selected(self, target, *, current=True):
        session = self._session(target.get('session_id'))
        event = self.brain.graph.get(target.get('observation_event_id'))
        if event is None or current and event.id != session['last']['event_id']:
            raise BrowserSessionError('browser.observation_stale')
        self._evidence().load(event.id, binding=session['binding'])
        if event.payload.get('session_id') != target.get('session_id'):
            raise BrowserSessionError('browser.observation_session_mismatch')
        action = _action(target.get('browser_action'))
        return session, event, action

    def sessions_view(self):
        goal = self.brain._active_intent_node()
        if goal is None:
            return []
        rows = []
        for event in select_nodes(self.brain.graph, 'Event', payload={'kind': SESSION_KIND,
                'standing_intent_id': goal.id}, provenance={'creator': self.brain.actor}, limit=20):
            identity = event.payload['session_id']
            current = self.sessions.get(identity)
            rows.append({'session_id': identity, 'binding': dict(event.payload['binding']),
                'relative_route': current['route'] if current else event.payload['relative_route'],
                'status': ('closed' if current['closed'] else 'active') if current else 'reopen_required',
                'observation_event_id': current['last']['event_id'] if current else event.payload['observation_event_id'],
                'pending_jobs': sorted(current['pending']) if current else [],
                'meaning': 'Reopen after restart; past gestures are never replayed.'})
        return rows

    def observation_image(self, reference):
        event = self.brain.graph.require(reference['event_id'])
        if any(event.payload.get(key) != reference.get(key) for key in ('session_id', 'observation_id', 'digest')):
            raise BrowserEvidenceError('observation_binding_mismatch')
        return self._evidence().input_image(event.id, binding=dict(event.payload['binding']))

    def latest_image(self):
        goal = self.brain._active_intent_node()
        if goal is None:
            return None
        records = select_nodes(self.brain.graph, 'Event', payload={'kind': OBSERVATION_KIND,
            'binding.goal_id': goal.id, 'binding.goal_digest': goal.digest,
            'binding.canonical_origin': self.origin,
            'binding.serving_commit': self.handler.route_deps.served_build.get('commit')},
            provenance={'creator': self.brain.actor}, limit=20)
        for event in records:
            binding = event.payload.get('binding') or {}
            if binding.get('goal_id') == goal.id and binding.get('goal_digest') == goal.digest:
                try:
                    return self._evidence().input_image(event.id, binding=dict(binding))
                except Exception:
                    continue  # Historical pixels are never substituted for current authority.
        return None

    @contextmanager
    def job_broker(self, graph):
        from .browser_http import BrowserHTTPBroker
        from .storage.service_launch import bound_service, close_bound_service
        service = self.brain.service
        bound = bound_service(service, service._native_reconcile.__self__, graph, executor=service.executor)
        brain = copy(self.brain)
        brain.graph, brain.service = graph, bound
        brain._generation_active = self.brain._generation_active
        broker = BrowserHTTPBroker(brain, self.handler, canonical_origin=self.origin)
        token = _JOB_BROKER.set((self, broker))
        try:
            yield broker
        finally:
            _JOB_BROKER.reset(token)
            close_bound_service(bound)

    def close(self):
        self.closed = True
        self.host.close_all()
