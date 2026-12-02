"""One native immediate notification attempt per target and channel."""

from .database import StorageError
from .notification_delivery import epoch, invoke


def reserve(notifier, channel, node):
    with notifier.graph.transaction() as tx:
        if epoch(tx)["epoch"] != notifier._notification_epoch:
            raise StorageError("storage.notification_worker_fenced")
        target = tx.require(node.id)
        if target.type == "Decision" or target.digest != node.digest:
            raise StorageError("storage.notification_target_mismatch")
        prior = tx.conn.execute("SELECT 1 FROM graph_nodes r JOIN graph_edges e "
            "ON e.workspace_id=r.workspace_id AND e.project_id=r.project_id AND e.src=r.id "
            "WHERE r.workspace_id=%s AND r.project_id=%s AND e.dst=%s AND e.type='receipt_of' "
            "AND e.kind='asserted' AND convert_from(r.payload,'UTF8')::jsonb->>'channel'=%s LIMIT 1",
            (tx.scope.workspace, tx.project, target.id, channel.channel_id)).fetchone()
        if prior:
            return None
        attempt = tx.put_node("Receipt", {"effect": "generic_notification_attempt", "channel": channel.channel_id,
            "target_id": target.id, "target_digest": target.digest, "recovery_epoch": notifier._notification_epoch},
            {"creator": "agentos"})
        tx.put_edge(attempt.id, target.id, "receipt_of")
        return attempt


def notify(notifier, node):
    from agentos.notification_digest import dispatch
    for channel in notifier.channels:
        attempt = reserve(notifier, channel, node)
        if attempt is None:
            continue
        def deliver(channel=channel, attempt=attempt):
            return invoke(notifier.graph, attempt, lambda: channel.deliver(node))
        def complete(result, error, _view=None, channel=channel, attempt=attempt):
            return notifier._record_notification_outcome(channel=channel, target=node, result=result, error=error,
                                                         attempt_receipt_id=attempt.id)
        dispatch(notifier, channel, f"notification:{node.id}", deliver, complete, {}, native=True)
