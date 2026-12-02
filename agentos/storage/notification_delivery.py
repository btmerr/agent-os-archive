"""Atomic digest attempts and one fenced provider invocation per attempt."""

import hashlib

from .database import StorageError, require_project
from .delivery_attempts import epoch
from .graph import GraphStore
from .notification_pending import pending, stale

ATTEMPTS = {
    "generic_notification_attempt": ("notification", "notification_dispatch", ("channel", "target_id", "target_digest")),
    "notification_digest_attempt": ("notification_digest", "notification_digest_dispatch",
        ("channel", "delivery_id", "delivery_semantics", "members")),
    "notification_attempt": ("notification", "notification_dispatch", ("channel", "decision", "schedule_receipt_id")),
    "approval_batch_attempt": ("approval_batch", "approval_batch_dispatch",
        ("channel", "creator", "episode_id", "provider_item_id", "members")),
}
# A digest attempt that is never dispatched: its members are covered exactly
# as an attempt covers them, so they leave the unattempted record for good.
WITHDRAWN = "withdrawn"
WITHDRAWAL_BATCH = 500


def worker_epoch(graph):
    with graph.database.transaction(graph.scope) as conn:
        require_project(conn, graph.scope, graph.project)
        return epoch(GraphStore(conn, graph.scope, graph.project, project_only=True))["epoch"]


def withdraw(notifier, channel, now, limit=WITHDRAWAL_BATCH):
    """Retire one finite batch of proven-stale members without a provider call.

    Selection reads a snapshot outside the commit-order lock. The token is
    read before that snapshot, so an unchanged token under the lock means the
    snapshot saw every commit: a concurrent change discards the selection and
    a later tick selects again. Recorded members are no longer unattempted,
    so a repeated or restarted pass never withdraws one twice.
    """
    graph = notifier.graph
    before = graph.project_mutation_token()
    with graph.database.transaction(graph.scope, snapshot=True) as conn:
        tx = GraphStore(conn, graph.scope, graph.project, project_only=True)
        conn.execute('SELECT agentos.require_access(%s,true)', (graph.project,))
        if epoch(tx)['epoch'] != notifier._notification_epoch:
            raise StorageError('storage.notification_worker_fenced')
        members = stale(tx, channel.channel_id, limit)
    if not members:
        return None
    with graph.transaction() as tx:
        if epoch(tx)["epoch"] != notifier._notification_epoch:
            raise StorageError("storage.notification_worker_fenced")
        if graph.project_mutation_token() != before:
            return None
        identity = hashlib.sha256((channel.channel_id + "\0" + WITHDRAWN + "\0" + "\0".join(
            member["receipt_id"] for member in members)).encode("utf-8")).hexdigest()
        return tx.put_node("Receipt", {"effect": "notification_digest_attempt", "channel": channel.channel_id,
            "delivery_id": identity, "delivery_semantics": WITHDRAWN, "members": members,
            "count": len(members), "withdrawn_at": now, "recovery_epoch": notifier._notification_epoch},
            {"creator": "agentos"})


def reserve(notifier, channel, now, prepare):
    graph = notifier.graph
    withdraw(notifier, channel, now)
    with graph.database.transaction(graph.scope, snapshot=True) as conn:
        tx = GraphStore(conn, graph.scope, graph.project, project_only=True)
        conn.execute('SELECT agentos.require_access(%s,true)', (graph.project,))
        if epoch(tx)['epoch'] != notifier._notification_epoch:
            raise StorageError('storage.notification_worker_fenced')
        before = graph.project_mutation_token()
        members = pending(tx, channel.channel_id)
        if not notifier._digest_due(members, now):
            return None
    with notifier.graph.transaction() as tx:
        if epoch(tx)["epoch"] != notifier._notification_epoch:
            raise StorageError("storage.notification_worker_fenced")
        # The writer lock fixes this project's graph and domain inputs. If
        # anything changed after selection, a later tick selects again.
        if graph.project_mutation_token() != before:
            return None
        return prepare(tx, channel, members, now, {"recovery_epoch": notifier._notification_epoch})


def find(tx, effect, attempt_id):
    from .query_documents import available
    indexed = available(tx.conn, tx.scope, tx.project, 'Receipt')
    document = 'query_payload' if indexed else "convert_from(payload,'UTF8')::jsonb"
    narrowing = 'AND query_effect=md5(%s) AND query_attempt_receipt_id=md5(%s) ' if indexed else ''
    row = tx.conn.execute("SELECT id FROM graph_nodes WHERE workspace_id=%s AND project_id=%s "
        "AND type='Receipt' " + narrowing + f"AND {document}->>'effect'=%s "
        f"AND {document}->>'attempt_receipt_id'=%s ORDER BY id LIMIT 1",
        (tx.scope.workspace, tx.project, *([effect, attempt_id] if indexed else []), effect, attempt_id)).fetchone()
    return tx.require(row["id"]) if row else None


def require_attempt(tx, attempt_id, payload):
    attempt = tx.require(attempt_id)
    contract = ATTEMPTS.get(attempt.payload.get("effect"))
    if (attempt.type != "Receipt" or contract is None
            or any(attempt.payload.get(key) != payload.get(key) for key in contract[2])):
        raise StorageError("storage.notification_attempt_mismatch")
    if attempt.payload.get("delivery_semantics") == WITHDRAWN:
        raise StorageError("storage.notification_attempt_withdrawn")
    if attempt.payload.get("recovery_epoch") != epoch(tx)["epoch"]:
        raise StorageError("storage.notification_worker_fenced")
    return attempt


def invoke(graph, attempt, deliver):
    # The process that commits this fact owns one call. Neither a restart nor
    # a duplicate background callback can turn a recorded dispatch into a retry.
    with graph.transaction() as tx:
        require_attempt(tx, attempt.id, attempt.payload)
        dispatch = ATTEMPTS[attempt.payload["effect"]][1]
        if find(tx, dispatch, attempt.id):
            raise StorageError("storage.notification_already_dispatched")
        receipt = tx.put_node("Receipt", {"effect": dispatch,
            "attempt_receipt_id": attempt.id, "channel": attempt.payload["channel"],
            "recovery_epoch": attempt.payload["recovery_epoch"]}, {"creator": "agentos"})
        tx.put_edge(receipt.id, attempt.id, "receipt_of")
    # Recovery requires old workers to stop before fencing. This committed
    # dispatch is uncertain if the process stops before/during/after I/O.
    return deliver()


def outcome(graph, payload):
    with graph.transaction() as tx:
        attempt_id = payload["attempt_receipt_id"]
        attempt = require_attempt(tx, attempt_id, payload)
        effect, dispatch, _ = ATTEMPTS[attempt.payload["effect"]]
        if payload.get("effect") != effect:
            raise StorageError("storage.notification_outcome_mismatch")
        if find(tx, dispatch, attempt_id) is None:
            raise StorageError("storage.notification_dispatch_required")
        prior = find(tx, effect, attempt_id)
        if prior:
            return prior
        receipt = tx.put_node("Receipt", payload, {"creator": "agentos"})
        tx.put_edge(receipt.id, attempt_id, "receipt_of")
        targets = ([payload["target_id"]] if attempt.payload["effect"] == "generic_notification_attempt" else
                   [payload["decision"]] if effect == "notification" else
                   [member["decision"] for member in payload["members"]] if effect == "approval_batch" else [])
        for target in targets:
            tx.put_edge(receipt.id, target, "receipt_of")
        return receipt


def complete_notification(graph, payload):
    identity = payload.get("attempt_receipt_id")
    if not isinstance(identity, str):
        raise StorageError("storage.notification_attempt_required")
    attempt = graph.require(identity)
    if attempt.payload.get("effect") == "generic_notification_attempt":
        payload = {**payload, "target_id": attempt.payload["target_id"], "target_digest": attempt.payload["target_digest"]}
    return outcome(graph, payload)
