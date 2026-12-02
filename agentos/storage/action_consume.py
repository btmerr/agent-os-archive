"""Invoke the existing service through the exact, epoch-fenced action reservation."""

import math
import time

from agentos import attention
from .action_capabilities import ActionCapabilities, result
from .database import FencedDatabase
from .project_graph import ProjectGraph
from .service_launch import bound_service, close_bound_service


def invoke(service, store, claim):
    graph = store.graph
    fenced = FencedDatabase(graph.database, graph.scope, graph.project,
        identity=('notification-action', str(claim['id']), str(claim['claim_token'])),
        validate=lambda conn: store.validate(conn, claim), scope_error='storage.notification_action_scope_mismatch')
    bound = bound_service(service, service._native_reconcile.__self__,
        ProjectGraph(fenced, graph.scope, graph.project), executor=service.executor)
    try:
        return bound.answer_decision(decision_id=claim['decision_id'], choice=claim['choice'],
            approver=str(claim['principal_id']), channel=claim['channel'])
    finally:
        close_bound_service(bound)


def consume(graph, service, *, nonce, choice=None, now=None):
    if not attention.policy_mod.get_bool('notify.safe_notification_actions'):
        return result(False, 'disabled')
    if not isinstance(nonce, str) or not 1 <= len(nonce) <= 256:
        return result(False, 'unknown')
    now = time.time() if now is None else float(now)
    if not math.isfinite(now) or now <= 0:
        raise ValueError('storage.notification_action_invalid_time')
    if graph is not service.graph:
        raise ValueError('storage.notification_action_service_mismatch')
    store = ActionCapabilities(graph)
    claim, response = store.reserve(nonce, choice, now)
    if response is not None:
        if response['ok']:
            response['result'] = attention._decision_and_mission_result(service, graph, claim['decision_id'])
        return response
    try:
        value = invoke(service, store, claim)
    except Exception:
        # The callback might have committed an Answer before losing its response.
        # A known reservation is never permission to repeat that callback.
        store.finish(claim, state='ambiguous', outcome='ambiguous', now=now)
        return result(False, 'ambiguous')
    store.finish(claim, state='consumed', outcome='consumed', now=now)
    return result(True, 'consumed', value)
