"""Native authorization for browser requests through the real serving handlers.

This is an in-process HTTP handler transport, not a TCP or proxy test. No
bearer, owner cookie, or synthetic owner identity enters the browser. The
internal request permit is a Python object that cannot be supplied in HTTP.
"""

from contextlib import nullcontext
from contextvars import ContextVar
from copy import deepcopy
from email.message import Message
from email.parser import BytesParser
from io import BytesIO
import base64
import hashlib
import json
from pathlib import Path
from urllib.parse import unquote, urlsplit
import re

from . import brain_delegation, brain_maintenance, brain_trust
from .ids import content_digest
from .storage.database import FencedDatabase, require_project
from .storage.project_graph import ProjectGraph

BINDING_FIELDS = frozenset({'goal_id', 'goal_digest', 'project_id', 'principal_id',
    'work_id', 'mission_id', 'canonical_origin', 'serving_commit'})
SUPPORTED_ACTIONS = frozenset({'create_work', 'plan_queued', 'reply', 'answer_decision'})
RECOVERY_KINDS = frozenset({'pipeline_recovery'})
ACTION_KIND = 'operator_brain.browser_action'
_ACTIVE_REQUEST = ContextVar('native_browser_request', default=None)


class BrowserRequestRefused(RuntimeError):
    """No effect was dispatched for this request."""
    browser_request_outcome = 'refused'
    def __init__(self, code):
        self.code = 'browser.' + code
        super().__init__(self.code)


class BrowserRequestUnknown(RuntimeError):
    """A reserved request needs observation; it must never be replayed."""
    browser_request_outcome = 'uncertain'
    def __init__(self, code='request_outcome_unknown'):
        self.code = 'browser.' + code
        super().__init__(self.code)


class _HTTPRollback(Exception):
    def __init__(self, response):
        self.response = response


def _refuse(code):
    raise BrowserRequestRefused(code)


def _origin(url):
    parts = urlsplit(url)
    if (parts.scheme not in {'http', 'https'} or not parts.hostname or parts.username
            or parts.password or parts.fragment):
        _refuse('origin_invalid')
    return parts.scheme + '://' + parts.netloc


def _database_origin(database):
    while isinstance(database, FencedDatabase):
        database = database.database
    return database.cache_identity


def _static_file_route(route):
    """Match the serving table's fixed-byte handlers, never HTML or API data."""
    from . import server
    handlers = {server._get_javascript, server._get_work_module, server._get_manifest,
                server._get_icon, server._get_stylesheet, server._get_font, server._get_force_graph}
    path = urlsplit(route).path
    for method, pattern, handler, auth in server._GET_ROUTES:
        if method == 'GET' and server._match_route_pattern(pattern, path)[0]:
            return auth == server._AUTH_BROWSER and handler in handlers
    return False


class BrowserHTTPBroker:
    def __init__(self, brain, handler, *, canonical_origin):
        self.brain, self.graph, self.handler = brain, brain.graph, handler
        if not isinstance(canonical_origin, str) or _origin(canonical_origin) != canonical_origin:
            _refuse('origin_invalid')
        self.canonical_origin = canonical_origin
        self.contexts = handler.request_contexts
        if (self.contexts is None or self.contexts.base.graph.scope != self.graph.scope
                or _database_origin(self.contexts.base.graph.database) != _database_origin(self.graph.database)):
            _refuse('serving_context_mismatch')
        from .storage.replay import RequestReplay
        self.replay = RequestReplay(self.graph.database, self._replay_scope)

    def _replay_scope(self, principal):
        if principal != str(self.graph.scope.principal):
            _refuse('principal_mismatch')
        return self.graph.scope

    def current_binding(self, binding):
        from .brain import BRAIN_EPOCH
        if (not isinstance(binding, dict) or set(binding) != BINDING_FIELDS
                or any(not isinstance(binding.get(key), str) or not binding[key] for key in
                       BINDING_FIELDS - {'work_id', 'mission_id'})
                or any(binding.get(key) is not None and not isinstance(binding[key], str)
                       for key in ('work_id', 'mission_id'))
                or not binding.get('work_id') and not binding.get('mission_id')
                or binding['project_id'] != str(self.graph.project)
                or binding['principal_id'] != str(self.graph.scope.principal)):
            _refuse('binding_invalid')
        if binding['canonical_origin'] != self.canonical_origin:
            _refuse('origin_changed')
        serving = self.handler.route_deps.served_build
        if serving.get('exact') is not True or serving.get('commit') != binding['serving_commit']:
            _refuse('serving_commit_changed')
        with self.graph.database.read_snapshot(self.graph.scope) as conn:
            require_project(conn, self.graph.scope, self.graph.project)
            if self.brain._authority_refusal(binding['goal_id']) is not None:
                _refuse('goal_inactive')
            goal = self.graph.get(binding['goal_id'])
            if (goal is None or goal.digest != binding['goal_digest'] or not brain_delegation._active_goal(
                    self.graph, goal, brain_epoch=BRAIN_EPOCH, actor=brain_trust.OPERATOR_ACTOR)):
                _refuse('goal_changed')
            member = conn.execute('SELECT role FROM memberships WHERE workspace_id=%s AND project_id=%s '
                'AND principal_id=%s', (self.graph.scope.workspace, self.graph.project,
                self.graph.scope.principal)).fetchone()
            if member is None or member['role'] != 'owner':
                _refuse('native_owner_required')
            # One validation observes one current scope. Reuse it only inside
            # this snapshot; every request/response fence starts a fresh read.
            scope = self.brain._goal_scope(goal)
            work = self._work_node(binding['work_id'])
            for identity in dict.fromkeys((binding['mission_id'], work)):
                if identity is not None and not self.brain._node_in_goal_scope(identity, goal, scope):
                    _refuse('target_outside_goal')
            if binding['work_id'] and binding['mission_id']:
                self._same_work(work, binding['mission_id'])
        return deepcopy(binding)

    def _same_work(self, left, right):
        from .intent_trace import resolve_work_membership
        if left == right:
            return
        roots = [resolve_work_membership(self.graph, self.graph.require(identity))['root']
                 for identity in (left, right)]
        if any(node is None for node in roots) or roots[0].id != roots[1].id:
            _refuse('work_membership_changed')

    @staticmethod
    def _work_node(value):
        if value is None:
            return None
        from .work_product import _parse_work_id
        try:
            return _parse_work_id(value)[1]
        except (TypeError, ValueError, AttributeError):
            _refuse('work_binding_invalid')

    def _proposal(self, binding, intent):
        self.current_binding(binding)
        if (not isinstance(intent, dict) or set(intent) != {'action', 'target'}
                or intent.get('action') not in SUPPORTED_ACTIONS):
            _refuse('native_intent_unsupported')
        proposal = self.brain._validate({**self.normalized_intent(intent), 'ask_first': True,
            'rationale': 'Perform this exact browser interaction under existing native authority.'})
        if proposal['action'] != 'answer_decision':
            self.brain._validate_semantics(proposal)
        mission_id = binding['mission_id']
        target = proposal['target']
        if proposal['action'] in {'plan_queued', 'reply'}:
            target_id = target.get('idea_id') or target.get('conversation_id')
            if mission_id and proposal['action'] == 'reply':
                from .intent_trace import resolve_planning_conversation
                current = resolve_planning_conversation(self.graph, self.graph.require(mission_id))
                if current is None or current.id != target_id:
                    _refuse('conversation_binding_changed')
            elif binding['work_id']:
                self._same_work(self._work_node(binding['work_id']), target_id)
        if proposal['action'] == 'answer_decision':
            from .service import decision_mission_target
            decision = self.graph.require(proposal['target']['decision_id'])
            if (decision.type != 'Decision' or decision.payload.get('kind') not in RECOVERY_KINDS
                    or decision_mission_target(self.graph, decision.id) != mission_id
                    or target['choice'] not in decision.payload.get('options', [])
                    or self.graph.neighbors(decision.id, edge_type='answers', direction='in')):
                _refuse('decision_kind_or_target_forbidden')
        if mission_id and proposal['action'] != 'submit_idea':
            proposal.update(mission_id=mission_id,
                mission_version=self.brain.service.operator_mission_version(mission_id))
            proposal['world_digest'] = content_digest({'binding': binding,
                'native_intent': intent, 'mission_version': proposal['mission_version']})
        return proposal

    @staticmethod
    def normalized_intent(intent):
        """Only Work's existing pure formatter changes the authority-bound text."""
        if intent.get('action') != 'create_work':
            return deepcopy(intent)
        from .work_product import WorkProduct
        target = intent.get('target')
        if (not isinstance(target, dict) or not isinstance(target.get('text'), str)
                or not 0 < len(target['text'].strip()) <= 10000):
            _refuse('work_text_exceeds_authority')
        text = WorkProduct._planning_text(WorkProduct.creation_document(target['text']))
        if target['text'].strip() not in text:
            _refuse('work_text_truncated')
        return {'action': 'submit_idea', 'target': {**target, 'text': text}}

    @staticmethod
    def normalization(intent):
        if intent.get('action') != 'create_work':
            return None
        from .work_product import WorkProduct
        normalized = BrowserHTTPBroker.normalized_intent(intent)
        return {'schema': 'agentos.browser-work-creation.v1',
            'input_digest': content_digest(intent), 'native_intent_digest': content_digest(normalized),
            'document_digest': content_digest(WorkProduct.creation_document(intent['target']['text']))}

    def _owner_authority(self, binding, intent, identity, *, before_id=None, admitted=False):
        from .brain import BRAIN_EPOCH
        decision = self.graph.get(identity) if isinstance(identity, str) else None
        if (decision is None or decision.type != 'Decision'
                or decision.provenance.get('creator') != brain_trust.OPERATOR_ACTOR
                or decision.payload.get('kind') != brain_trust.AUTHORIZATION_KIND
                or decision.payload.get('brain_epoch') != BRAIN_EPOCH
                or decision.payload.get('agent_role') != 'operator'
                or decision.payload.get('standing_intent_id') != binding['goal_id']
                or decision.payload.get('repository_identity') != self.brain._repository_identity()
                or any(decision.payload.get(key) != intent[key] for key in ('action', 'target'))):
            _refuse('owner_authorization_invalid')
        answer = brain_delegation._owner_answer(self.graph, decision, actor=brain_trust.OPERATOR_ACTOR)
        if answer is None or before_id and not decision.id < answer.id < before_id:
            _refuse('owner_authorization_required')
        if (not admitted and decision.payload.get('mission_version') is not None
                and (decision.payload.get('mission_id') != binding['mission_id']
                     or decision.payload['mission_version'] != self.brain.service.operator_mission_version(binding['mission_id']))):
            _refuse('mission_version_changed')

    def prepare_intent(self, binding, native_intent, authorization_id=None):
        proposal = self._proposal(binding, native_intent)
        if authorization_id is not None:
            self._owner_authority(binding, self.normalized_intent(native_intent), authorization_id)
            authorization = {'authorization_id': authorization_id}
        else:
            _classification, provenance = self.brain._trust_provenance(proposal,
                observed_world_digest=proposal.get('world_digest'))
            grant = provenance.get('goal_delegation')
            if not isinstance(grant, dict):
                _refuse('native_authorization_required')
            authorization = {'goal_delegation': grant}
        if proposal.get('mission_id'):
            authorization['mission_binding'] = self.mission_binding(proposal, authorization_id)
        if normalized := self.normalization(native_intent):
            authorization['normalization'] = normalized
        return authorization

    def mission_binding(self, proposal, authorization_id=None):
        result = {key: proposal[key] for key in ('mission_id', 'mission_version', 'world_digest') if key in proposal}
        if authorization_id and result:
            decision = self.graph.require(authorization_id)
            if decision.payload.get('world_digest') is not None:
                if any(decision.payload.get(key) != result[key] for key in ('mission_id', 'mission_version')):
                    _refuse('authorization_mission_changed')
                result['world_digest'] = decision.payload['world_digest']
        return result

    def effect_projection(self, binding, action_id, *, historical=False):
        """Immutable effect metadata, kept outside the untouched HTTP response."""
        from .storage.node_reads import select
        if historical:
            if (not isinstance(binding, dict) or set(binding) != BINDING_FIELDS
                    or binding.get('project_id') != str(self.graph.project)
                    or binding.get('principal_id') != str(self.graph.scope.principal)):
                _refuse('historical_scope_invalid')
            with self.graph.database.read_snapshot(self.graph.scope) as conn:
                require_project(conn, self.graph.scope, self.graph.project)
                goal = self.graph.get(binding['goal_id'])
                if goal is None or goal.digest != binding['goal_digest']:
                    _refuse('historical_goal_invalid')
        else:
            self.current_binding(binding)
        admission = self._admission(binding, action_id)
        rows = select(self.graph, 'Event', payload={'kind': 'operator_brain.action',
            'browser_action_id': action_id}, provenance={'creator': brain_trust.OPERATOR_ACTOR}, limit=2)
        if not rows:
            return None
        if len(rows) != 1:
            _refuse('native_effect_ambiguous')
        event = rows[0]
        if not self._effect_binds(event, admission) or not _audited_effect(self.graph, event):
            _refuse('native_effect_audit_failed')
        return {'event_id': event.id, 'event_digest': event.digest,
            'native_intent': {'action': event.payload['action'], 'target': event.payload['target']},
            'result': event.payload['result'], 'normalization': event.payload.get('browser_normalization')}

    def _effect_binds(self, event, admission):
        authority = admission.payload.get('authorization') or {}
        original = admission.payload.get('native_intent') or {}
        observed = {key: event.payload.get(key) for key in ('action', 'target')}
        normalization = authority.get('normalization')
        matches = (observed == original if original.get('action') != 'create_work' else
            isinstance(normalization, dict) and normalization.get('input_digest') == content_digest(original)
            and normalization.get('native_intent_digest') == content_digest(observed)
            and event.payload.get('browser_normalization') == normalization)
        if (not matches or event.id <= admission.id or event.payload.get('status') != 'success'
                or event.payload.get('standing_intent_id') != admission.payload.get('standing_intent_id')
                or event.payload.get('goal_delegation') != authority.get('goal_delegation')
                or event.payload.get('authorization_id') != authority.get('authorization_id')
                or any(event.payload.get(key) != value for key, value in authority.get('mission_binding', {}).items())
                or not any(node.id == admission.id for _, node in self.graph.neighbors(event.id, edge_type='derived_from'))):
            return False
        with self.graph.database.read_snapshot(self.graph.scope) as conn:
            row = conn.execute("SELECT principal_id FROM journal WHERE workspace_id=%s AND project_id=%s "
                "AND stream=%s AND kind='graph.node_created'", (self.graph.scope.workspace,
                self.graph.project, 'node:' + event.id)).fetchone()
        return bool(row and row['principal_id'] == self.graph.scope.principal)

    def _admission(self, binding, action_id):
        from .brain import BRAIN_EPOCH
        event = self.graph.get(action_id) if isinstance(action_id, str) else None
        if (event is None or event.type != 'Event' or event.provenance.get('creator') != brain_trust.OPERATOR_ACTOR
                or event.payload.get('kind') != ACTION_KIND or event.payload.get('phase') != 'admitted'
                or event.payload.get('brain_epoch') != BRAIN_EPOCH or event.payload.get('agent_role') != 'operator'
                or event.payload.get('standing_intent_id') != binding['goal_id']
                or event.payload.get('goal_digest') != binding['goal_digest']
                or event.payload.get('binding') != binding or event.payload.get('repo_root') != self.brain.repo_root
                or event.payload.get('action_id') != event.id):
            _refuse('action_admission_invalid')
        with self.graph.database.read_snapshot(self.graph.scope) as conn:
            row = conn.execute("SELECT principal_id FROM journal WHERE workspace_id=%s AND project_id=%s "
                "AND stream=%s AND kind='graph.node_created'", (self.graph.scope.workspace,
                self.graph.project, 'node:' + event.id)).fetchone()
        if row is None or row['principal_id'] != self.graph.scope.principal:
            _refuse('action_principal_invalid')
        return event

    def request_authorizer(self, binding, action_id, request_id, method, url, headers, body):
        self.current_binding(binding)
        if (not isinstance(url, str) or len(url) > 8192 or _origin(url) != binding['canonical_origin']
                or method not in {'GET', 'POST'} or type(body) is not bytes
                or not isinstance(request_id, str) or not 1 <= len(request_id) <= 256):
            _refuse('request_invalid')
        clean_headers = _headers(headers, len(body))
        parts = urlsplit(url)
        route = parts.path + ('?' + parts.query if parts.query else '')
        event = self._admission(binding, action_id) if method == 'POST' else None
        permit = _RequestPermit(self, binding, event, method, route, body)
        if event is not None:
            permit.match_intent()
            key = 'browser:' + event.id
            digest = content_digest({'action': event.digest, 'method': method, 'url': url,
                'body_sha256': hashlib.sha256(body).hexdigest()})
            decision = self.replay.begin(str(self.graph.scope.principal), key, route, digest, follower_timeout=0)
            if decision.action == 'replay':
                return _decode_response(json.loads(decision.response_json))
            if decision.action == 'conflict':
                _refuse('request_idempotency_conflict')
            if decision.action != 'execute':
                raise BrowserRequestUnknown()
        try:
            response = self._dispatch(permit, clean_headers)
            if permit.static_read:
                self.current_binding(binding)  # Fresh after bytes are buffered, before returning them.
            if event is not None:
                self.replay.complete(str(self.graph.scope.principal), key, route, digest,
                    response['status'], json.dumps(_encode_response(response)))
            permit.launch()
            return response
        except BrowserRequestRefused as error:
            if event is None and permit.static_read:
                raise
            if event is not None and (not permit.admitted or permit.atomic):
                response = {'status': 403, 'headers': {'Content-Type': 'application/json',
                    'X-AgentOS-Commit': binding['serving_commit']},
                    'body': json.dumps({'error': error.code, 'effect': False}).encode()}
                self.replay.complete(str(self.graph.scope.principal), key, route, digest,
                    response['status'], json.dumps(_encode_response(response)))
                raise
            raise BrowserRequestUnknown() from None
        except BaseException as error:
            if event is not None:
                # The pending native replay record is the durable uncertainty.
                raise BrowserRequestUnknown() from error
            raise
        finally:
            permit.close()

    def _dispatch(self, permit, headers):
        request = object.__new__(self.handler)
        request.command, request.path = permit.method, permit.route
        request.request_version = 'HTTP/1.1'
        request.requestline = permit.method + ' ' + permit.route + ' HTTP/1.1'
        request.client_address, request.close_connection = ('127.0.0.1', 0), True
        request.headers = headers
        request.rfile, request.wfile = BytesIO(permit.body), BytesIO()
        request._agentos_browser_request = permit
        # Planning admission and its Mission claim share a bounded transaction.
        # Recovery owns its Answer transaction and may continue into long proof.
        token = _ACTIVE_REQUEST.set(permit)
        try:
            with (self.graph.transaction() if permit.atomic else nullcontext()):
                if permit.atomic:
                    with self.graph.database.transaction(self.graph.scope) as conn:
                        permit.start_position = conn.execute('SELECT position FROM journal_heads WHERE workspace_id=%s',
                            (self.graph.scope.workspace,)).fetchone()['position']
                    permit.claim()
                getattr(self.handler, 'do_' + permit.method)(request)
                result = _response(request.wfile.getvalue())
                if permit.atomic and result['status'] >= 400:
                    raise _HTTPRollback(result)
                if permit.event is not None and result['status'] < 400:
                    if permit.intent.get('action') == 'create_work':
                        permit.record_creation(result)
                    elif permit.intent.get('action') in {'plan_queued', 'reply'}:
                        permit.record_job(result)
        except _HTTPRollback as refused:
            permit.pending_jobs.clear()
            result = refused.response
        finally:
            _ACTIVE_REQUEST.reset(token)
        return result


def _headers(values, length):
    if not isinstance(values, dict):
        _refuse('headers_invalid')
    result = Message()
    for name, value in values.items():
        if (not isinstance(name, str) or not isinstance(value, str) or '\r' in name + value or '\n' in name + value
                or name.lower() in {'authorization', 'proxy-authorization', 'cookie', 'tailscale-user-login'}):
            _refuse('credential_or_header_forbidden')
        if name.lower() not in {'content-length', 'transfer-encoding', 'connection'}:
            result[name] = value
    result['Content-Length'] = str(length)
    return result


def _response(raw):
    head, separator, body = raw.partition(b'\r\n\r\n')
    if not separator:
        raise BrowserRequestUnknown('response_incomplete')
    status_line, _, values = head.partition(b'\r\n')
    status = int(status_line.split(b' ', 2)[1])
    headers = {key: value for key, value in BytesParser().parsebytes(values).items()
        if key.lower() not in {'set-cookie', 'authorization', 'proxy-authorization'}}
    return {'status': status, 'headers': headers, 'body': body}


def _encode_response(response):
    return {**response, 'body': base64.b64encode(response['body']).decode('ascii')}


def _decode_response(response):
    return {**response, 'body': base64.b64decode(response['body'], validate=True)}


class _RequestPermit:
    """One request's private service and authority; never shared between reads."""
    def __init__(self, broker, binding, event, method, route, body):
        self.broker, self.binding, self.event = broker, deepcopy(binding), event
        self.method, self.route, self.body = method, route, body
        self.scope, self.project = broker.graph.scope, broker.graph.project
        self.intent = deepcopy(event.payload.get('native_intent')) if event else None
        self.authorization = deepcopy(event.payload.get('authorization')) if event else None
        self.atomic = event is not None and isinstance(self.intent, dict) and self.intent.get('action') != 'answer_decision'
        self.service, self.jobs, self.pending_jobs = None, None, []
        self.admitted = False
        self.provenance = None
        self.start_position = None
        self.static_read = False

    def authenticate(self, base, request):
        if (base.graph.scope != self.scope or self.broker.contexts.base is not base
                or request.command != self.method or request.path != self.route):
            _refuse('request_context_changed')
        self.fence(None)
        return self.scope, False

    def identity(self, graph, request):
        if graph.scope != self.scope or graph.project != self.project:
            _refuse('request_project_changed')
        self.fence(None)
        request._native_browser_actor = brain_trust.OPERATOR_ACTOR
        request._native_browser_owner = False
        return True

    def match_intent(self):
        if not isinstance(self.intent, dict) or not isinstance(self.authorization, dict):
            _refuse('native_intent_required')
        from .limit_policy import body_length
        body_length(str(len(self.body)))
        try:
            body = json.loads(self.body.decode('utf-8'), parse_constant=lambda _value: _refuse('body_invalid'))
        except (ValueError, UnicodeError):
            _refuse('body_invalid')
        if not isinstance(body, dict) or '?' in self.route:
            _refuse('body_or_route_invalid')
        action, target = self.intent.get('action'), self.intent.get('target')
        if not isinstance(target, dict):
            _refuse('native_intent_invalid')
        expected, fields = None, set()
        if self.route == '/api/v1/work' and action == 'create_work':
            fields = {'text', 'repo_root'}
            expected = {'text': str(body.get('text', '')).strip(), 'engine': target.get('engine')}
            if target.get('evidence_id'):
                expected['evidence_id'] = target['evidence_id']
            if Path(str(body.get('repo_root') or '')).resolve() != Path(self.broker.brain.repo_root).resolve():
                _refuse('submission_target_changed')
        elif (match := re.fullmatch(r'/api/v1/conversations/([^/]+)/reply', self.route)) and action == 'reply':
            fields = {'message', 'amendments', 'expected_conversation_id'}
            expected = {'conversation_id': unquote(match[1]), 'message': body.get('message')}
            expected.update({key: body[key] for key in fields - {'message'} if key in body})
        elif (match := re.fullmatch(r'/api/v1/decisions/([^/]+)/answer', self.route)) and action == 'answer_decision':
            fields, expected = {'choice'}, {'decision_id': unquote(match[1]), 'choice': body.get('choice')}
        elif (match := re.fullmatch(r'/api/v1/work/([^/]+)/handle', self.route)) and action == 'plan_queued':
            from .work_product import WorkProduct
            from .server import default_planning_engine
            fields = {'revision_digest', 'engine', 'execution_engine', 'review_engine'}
            work_id = unquote(match[1])
            if work_id != self.binding['work_id']:
                _refuse('work_target_changed')
            current = WorkProduct(self.broker.brain.service).handle_target(work_id,
                revision_digest=body.get('revision_digest'))
            if current['kind'] != 'plan_queued_idea':
                _refuse('work_not_plannable')
            expected = {'idea_id': current['idea_id'],
                'engine': body.get('engine') or default_planning_engine(self.broker.brain.service)}
            expected.update({key: body[key] for key in ('execution_engine', 'review_engine') if body.get(key) is not None})
        if expected is None or target != expected or set(body) - fields:
            _refuse('native_intent_request_mismatch')
        self.fence(None)
        self.provenance = self.effect_provenance()

    def effect_provenance(self):
        if 'authorization_id' in self.authorization:
            decision = self.broker.graph.require(self.authorization['authorization_id'])
            return {key: decision.payload[key] for key in ('trust_contract_version', 'action_class', 'trust_band',
                'repository_identity', 'eligibility', 'trust_snapshot', 'authorization_mode', 'ask_first')}
        proposal = self.broker._proposal(self.binding, self.intent)
        _classification, trust = self.broker.brain._trust_provenance(proposal,
            observed_world_digest=proposal.get('world_digest'))
        if trust.get('goal_delegation') != self.authorization['goal_delegation']:
            _refuse('effect_authority_changed')
        return trust

    def fence(self, _conn):
        from .brain import BRAIN_EPOCH
        self.broker.current_binding(self.binding)
        if self.event is None:
            return
        authorization = self.authorization
        if (not isinstance(authorization, dict)
                or set(authorization) - {'authorization_id', 'goal_delegation', 'mission_binding', 'normalization'}
                or ('authorization_id' in authorization) == ('goal_delegation' in authorization)):
            _refuse('native_authorization_invalid')
        normalized = self.broker.normalized_intent(self.intent)
        if authorization.get('normalization') != self.broker.normalization(self.intent):
            _refuse('formatter_binding_changed')
        if 'authorization_id' in authorization:
            self.broker._owner_authority(self.binding, normalized, authorization['authorization_id'],
                before_id=self.event.id, admitted=self.admitted)
        else:
            grant = authorization['goal_delegation']
            if not isinstance(grant, dict) or grant.get('goal_id') != self.binding['goal_id']:
                _refuse('grant_goal_changed')
            brain, action, target = self.broker.brain, normalized['action'], normalized['target']
            if self.admitted:
                # The admitted command may itself advance its Mission or interview.
                # Retain owner/Goal/repository/path authority, not its old workflow state.
                decision = brain.graph.require(grant['decision_id'])
                if brain_maintenance.is_binding(grant):
                    brain_maintenance._grant(brain.graph, decision, brain._repository_identity())
                    brain_maintenance._covered(brain.graph, decision, brain.graph.require(grant['mission_id']))
                else:
                    brain_delegation._require_grant(brain.graph, grant, action_class=grant['action_class'],
                        repository_identity=brain._repository_identity(), brain_epoch=BRAIN_EPOCH, actor=brain.actor)
            elif action == 'submit_idea':
                if target.get('evidence_id'):
                    from .goal_contract import parse_goal_contract
                    brain_delegation.require_derived_idea(brain.graph, delegation=grant,
                        evidence_id=target['evidence_id'], text=target['text'],
                        contract=parse_goal_contract(brain._active_intent_node().payload['statement']),
                        repository_identity=brain._repository_identity(), brain_epoch=BRAIN_EPOCH, actor=brain.actor)
                else:
                    brain_delegation.require_submit_idea(brain.graph, delegation=grant,
                        text=target['text'], engine=target['engine'], repository_identity=brain._repository_identity(),
                        brain_epoch=BRAIN_EPOCH, actor=brain.actor)
            else:
                from .brain_autopilot import effect_refusal
                error = effect_refusal(brain, action, target, grant)
                if error is not None:
                    raise error
                if action not in {'reply', 'plan_queued'}:
                    _refuse('grant_action_unsupported')
        if not self.admitted:
            proposal = self.broker._proposal(self.binding, self.intent)
            expected = self.broker.mission_binding(proposal, authorization.get('authorization_id'))
            if authorization.get('mission_binding', {}) != expected:
                _refuse('mission_binding_changed')

    def claim(self):
        if self.admitted:
            return
        self.fence(None)
        observed = self.authorization.get('mission_binding') if self.authorization else None
        from .brain_planning import requires_mission_claim
        if requires_mission_claim(self.intent, observed):
            result = self.broker.brain.service.claim_operator_brain_action(**observed,
                action=self.intent['action'], actor=brain_trust.OPERATOR_ACTOR,
                goal_delegation=self.authorization.get('goal_delegation'))
            if result.get('effect') is not True:
                _refuse('mission_action_' + str(result.get('status', 'refused')))
        self.admitted = True

    def record_creation(self, response):
        from .work_product import WorkProduct
        brain, graph = self.broker.brain, self.broker.graph
        normalized = self.broker.normalized_intent(self.intent)
        try:
            work = json.loads(response['body'])
            work_id = work['work_id']
            if not isinstance(work_id, str) or not work_id.startswith('idea-'):
                raise ValueError
            idea = graph.get(work_id.removeprefix('idea-'))
        except (ValueError, KeyError, TypeError):
            _refuse('creation_result_invalid')
        document = WorkProduct.creation_document(self.intent['target']['text'])
        if (idea is None or idea.type != 'Idea' or idea.id <= self.event.id or idea.provenance.get('creator') != brain.actor
                or idea.payload.get('text') != normalized['target']['text']
                or idea.payload.get('work_revision') != document
                or not brain._node_in_repository(idea)
                or graph.neighbors(idea.id, edge_type='supersedes') or not graph.verify(idea.id)):
            _refuse('creation_result_mismatch')
        with graph.database.read_snapshot(graph.scope) as conn:
            created = conn.execute("SELECT position,principal_id FROM journal WHERE workspace_id=%s AND project_id=%s "
                "AND stream=%s AND kind='graph.node_created'", (self.scope.workspace, self.project,
                'node:' + idea.id)).fetchone()
        if (created is None or created['principal_id'] != self.scope.principal
                or self.start_position is None or created['position'] <= self.start_position):
            _refuse('creation_request_binding_invalid')
        result = {'id': idea.id, 'idea_id': idea.id, 'work_id': work_id,
                  'idea_digest': idea.digest, 'planning_requested': False}
        event = self.record_effect(normalized, result,
            'Created the saved Work through its original browser handler; planning has not started.')
        brain_delegation.record_created_targets(brain, 'submit_idea', result, self.event.id, event)
        if not brain._node_in_goal_scope(idea.id, brain._active_intent_node()):
            _refuse('creation_goal_link_failed')

    def record_job(self, response):
        try:
            identity = json.loads(response['body'])['job_id']
            job = self.jobs.get(identity)
            request = job['request']
        except (ValueError, KeyError, TypeError):
            _refuse('job_result_invalid')
        expected_kind = 'reply' if self.intent['action'] == 'reply' else 'plan_queued_idea'
        if (job['kind'] != expected_kind or job['status'] != 'queued' or identity not in self.pending_jobs
                or request.get('actor') != str(self.scope.principal)
                or any(request.get(key) != value for key, value in self.intent['target'].items())):
            _refuse('job_result_mismatch')
        self.record_effect(self.broker.normalized_intent(self.intent),
            {'job_id': identity, 'status': 'queued'}, 'The browser request queued a native planning Job; it has not completed.')

    def record_effect(self, normalized, result, report):
        brain, graph = self.broker.brain, self.broker.graph
        trust = dict(self.provenance)
        if 'authorization_id' in self.authorization:
            trust['authorization_id'] = self.authorization['authorization_id']
        event = brain._event('operator_brain.action', {**normalized, **trust,
            **self.authorization.get('mission_binding', {}), 'repo_root': brain.repo_root,
            'standing_intent_id': self.binding['goal_id'], 'status': 'success', 'result': result,
            'report': report, 'browser_action_id': self.event.id,
            **({'browser_normalization': self.authorization['normalization']}
               if self.authorization.get('normalization') else {})}, self.event.id)
        if not _audited_effect(graph, event):
            _refuse('native_effect_audit_failed')
        return event

    def handler(self, factory, principals, replay):
        from .storage.service_launch import bound_service
        from .storage.service_jobs import ServiceJobs
        base = self.broker.brain.service
        if self.event is None and self.method == 'GET' and _static_file_route(self.route):
            # RequestContexts already authenticated and selected this project.
            # Static handlers ignore the service; avoid constructing another
            # MissionService and its graph-backed settings for fixed assets.
            # This handler/jobs pair belongs to this request. Authority is not cached.
            self.static_read = True
            self.jobs = ServiceJobs(base)
            return factory(base, self.jobs, ts_identity=None, principal_store=principals,
                request_replay=replay, brain_runtime=None, _request_context=True)
        database = FencedDatabase(self.broker.graph.database, self.scope, self.project,
            identity=('browser', self.event.id if self.event else id(self)), validate=self.fence,
            scope_error='storage.browser_scope_mismatch', read_only_validation=True)
        graph = ProjectGraph(database, self.scope, self.project, blobs=self.broker.graph.blobs)
        graph.runtime_config = dict(getattr(self.broker.graph, 'runtime_config', {}))
        self.service = bound_service(base, base._native_reconcile.__self__, graph, executor=base.executor)
        self.service.startup_canaries_ready = base.startup_canaries_ready
        self.jobs = ServiceJobs(self.service)
        from . import brain_scope_narrowing
        grant = (self.authorization or {}).get('goal_delegation')
        if brain_scope_narrowing.is_binding(grant):
            submit = self.jobs.submit
            def narrowed_submit(*, meta=None, **kwargs):
                metadata = brain_scope_narrowing.admission_metadata(self.broker.brain, self.intent['target'], grant)
                return submit(meta={**(meta or {}), **metadata}, **kwargs)
            self.jobs.submit = narrowed_submit
        self.jobs.launch = self.pending_jobs.append
        from .storage.http_brain import ScopedBrain
        runtime = self.broker.contexts.brain_runtime
        view = ScopedBrain(runtime, self.service, self.jobs) if runtime is not None else None
        return factory(self.service, self.jobs, ts_identity=None, principal_store=principals,
            request_replay=replay, brain_runtime=view, _request_context=True)

    def launch(self):
        for identity in self.pending_jobs:
            self.broker.brain.jobs.launch(identity)

    def close(self):
        if self.jobs is not None:
            self.jobs.close()
        if self.service is not None:
            from .storage.service_launch import close_bound_service
            close_bound_service(self.service)


def internal_request(request):
    value = getattr(request, '_agentos_browser_request', None)
    return value if isinstance(value, _RequestPermit) and _ACTIVE_REQUEST.get() is value else None


def claim_pipeline_choice(graph, decision, choice):
    """Called inside the existing native Answer transaction; ordinary routes are unchanged."""
    permit = _ACTIVE_REQUEST.get()
    if permit is None:
        return
    if (not isinstance(permit, _RequestPermit) or graph.scope != permit.scope or graph.project != permit.project
            or permit.intent != {'action': 'answer_decision',
                'target': {'decision_id': decision.id, 'choice': choice}}):
        _refuse('recovery_intent_changed')
    permit.claim()


def record_pipeline_choice(graph, decision, answer, receipt=None):
    """Retain the actual choice before a long continuation or response loss."""
    permit = _ACTIVE_REQUEST.get()
    if permit is None:
        return
    claim_pipeline_choice(graph, decision, answer.payload['choice'])
    if (answer.type != 'Answer' or answer.provenance.get('creator') != brain_trust.OPERATOR_ACTOR
            or not any(node.id == decision.id for _, node in graph.neighbors(answer.id, edge_type='answers'))):
        _refuse('recovery_answer_binding_invalid')
    result = {'decision_id': decision.id, 'answer_id': answer.id, 'choice': answer.payload['choice'],
        'mission_id': permit.binding['mission_id'], 'status': 'recorded', 'pipeline_complete': False,
        **({'receipt_id': receipt.id} if receipt is not None else {})}
    permit.record_effect(permit.intent, result,
        'Recorded the browser recovery choice; any pipeline continuation has its own native outcome.')


def _audited_effect(graph, event):
    if event.payload.get('goal_delegation') is not None:
        return brain_delegation.audit_delegated_effect(graph, event)
    decision = graph.get(str(event.payload.get('authorization_id') or ''))
    answer = brain_delegation._owner_answer(graph, decision, actor=brain_trust.OPERATOR_ACTOR) if decision else None
    return bool(answer and brain_trust.action_has_valid_authorization(graph, event,
        owner_actors={answer.provenance['creator']}))


def refresh_installed_runtime(runtime):
    if runtime._browser_install is not None:
        from .brain_browser import refresh_runtime
        refresh_runtime(runtime)


def install_serving_runtime(service, runtime, server, handler):
    from .brain_browser import install_runtime
    install_runtime(runtime, handler, 'http://127.0.0.1:' + str(server.server_port))
