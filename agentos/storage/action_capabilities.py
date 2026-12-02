"""Native notification capabilities; reserved response loss never repeats an action."""

from contextlib import contextmanager
from uuid import uuid4
import hashlib
import math
import secrets

from agentos import attention
from .database import StorageError, require_project
from .graph import GraphStore
from .launch_reservations import epoch
from . import action_history as history


def result(ok, outcome, value=None):
    return dict(ok=ok, outcome=outcome, result=value)


class ActionCapabilities:
    def __init__(self, graph):
        self.graph = graph

    @contextmanager
    def access(self):
        with self.graph.transaction() as tx:
            member = tx.conn.execute("SELECT role FROM memberships WHERE workspace_id=%s AND project_id=%s AND principal_id=%s",
                (tx.scope.workspace, tx.project, tx.scope.principal)).fetchone()
            if member is None or member['role'] != 'owner':
                raise StorageError('storage.notification_action_owner_required')
            yield tx

    def mint(self, *, decision, choice, channel, actor, now):
        if not isinstance(channel, str) or not channel.strip() or len(channel) > 128 or not math.isfinite(now) or now <= 0:
            raise ValueError('storage.notification_action_invalid_request')
        with self.access() as tx:
            current = tx.require(decision.id)
            if current.type != 'Decision' or current.digest != decision.digest:
                raise StorageError('storage.notification_action_decision_mismatch')
            if choice not in attention.safe_notification_action_choices(current):
                return None
            if tx.neighbors(current.id, edge_type='answers', direction='in', limit=1):
                return None
            nonce = secrets.token_urlsafe(32)
            digest = hashlib.sha256(nonce.encode()).hexdigest()
            row = tx.conn.execute("INSERT INTO notification_actions(workspace_id,project_id,principal_id,id,nonce_digest,"
                "decision_id,decision_digest,choice,channel,issued_at,expires_at,epoch,version,state,source_position) "
                "VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,0,'pending',"
                "(SELECT position FROM journal_heads WHERE workspace_id=%s)) RETURNING *",
                (tx.scope.workspace, tx.project, tx.scope.principal, uuid4(), digest, current.id,
                 attention.decision_content_digest(current), choice, channel, now, now + attention.CAPABILITY_LIFETIME_SECONDS,
                 epoch(tx.conn, tx.scope, tx.project), tx.scope.workspace)).fetchone()
            history.record(tx, row)
            return nonce

    def reserve(self, nonce, choice, now):
        digest = hashlib.sha256(nonce.encode()).hexdigest()
        with self.access() as tx:
            row = tx.conn.execute("SELECT * FROM notification_actions WHERE workspace_id=%s AND project_id=%s AND nonce_digest=%s",
                (tx.scope.workspace, tx.project, digest)).fetchone()
            if row is None:
                return None, result(False, 'unknown')
            if row['epoch'] != epoch(tx.conn, tx.scope, tx.project):
                return None, result(False, 'stale_state')
            if row['state'] != 'pending':
                outcome = 'replayed' if row['state'] == 'consumed' else 'ambiguous' if row['state'] == 'reserved' else row['outcome']
                return row, result(row['state'] == 'consumed', outcome)
            reason = reject_reason(tx, row, choice, now)
            if reason:
                history.settle(tx, row, state='expired' if reason == 'expired' else 'rejected', outcome=reason, now=now)
                return None, result(False, reason)
            reserved = tx.conn.execute("UPDATE notification_actions SET state='reserved',claim_token=%s,version=version+1 "
                "WHERE workspace_id=%s AND id=%s RETURNING *", (uuid4(), tx.scope.workspace, row['id'])).fetchone()
            history.record(tx, reserved, receipt=False)
            return reserved, None

    def validate(self, conn, claim):
        scope, project = self.graph.scope, self.graph.project
        require_project(conn, scope, project, write=True)
        row = conn.execute("SELECT * FROM notification_actions WHERE workspace_id=%s AND project_id=%s AND id=%s",
                           (scope.workspace, project, claim['id'])).fetchone()
        if (row is None or row['state'] != 'reserved' or row['claim_token'] != claim['claim_token']
                or row['version'] != claim['version'] or row['epoch'] != epoch(conn, scope, project)):
            raise StorageError('storage.notification_action_fenced')
        return row

    def finish(self, claim, *, state, outcome, now):
        with self.access() as tx:
            row = self.validate(tx.conn, claim)
            history.settle(tx, row, state=state, outcome=outcome, now=now)


def reject_reason(tx, row, choice, now):
    if now >= row['expires_at']:
        return 'expired'
    if choice is not None and str(choice) != row['choice']:
        return 'wrong_choice'
    decision = tx.get(row['decision_id'])
    if decision is None or decision.type != 'Decision':
        return 'stale_state'
    if attention.decision_content_digest(decision) != row['decision_digest']:
        return 'stale_digest'
    if row['choice'] not in attention.safe_notification_action_choices(decision):
        return 'stale_state'
    if tx.neighbors(decision.id, edge_type='answers', direction='in', limit=1):
        return 'already_answered'
    return None
