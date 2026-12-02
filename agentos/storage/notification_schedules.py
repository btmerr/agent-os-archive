"""Claim due single and grouped Decision notifications in one scoped transaction."""

from agentos.graph import Graph
from .database import StorageError
from .delivery_attempts import epoch
from .graph import GraphStore, project_neighbors
from .notification_pending import scheduled


class DecisionGraph(GraphStore):
    def neighbors(self, node_id, **options):
        return project_neighbors(self.conn, self.scope, self.project, node_id, **options)

    def head_of(self, node_id):
        return Graph.head_of(self, node_id)


def reserve(notifier, now):
    """Claim one due job, recording its attempt before any provider I/O.

    A schedule's recipient travels into its duplicate key, suppression,
    approval-batch group and attempt, so one recipient's claim or outcome
    never resolves another recipient's schedule.
    """
    from agentos.attention import notification_tier_for_decision, mission_approval_target, TIER_NEEDS_YOU
    from agentos.notification_approval import prepare
    from agentos.notification_decision import recipient_key
    channels = {channel.channel_id: channel for channel in notifier.channels}
    jobs, outcomes, groups, singles, seen = [], [], {}, [], set()
    graph = notifier.graph
    with graph.database.transaction(graph.scope, snapshot=True) as conn:
        reader = DecisionGraph(conn, graph.scope, graph.project, project_only=True)
        conn.execute('SELECT agentos.require_access(%s,true)', (graph.project,))
        if epoch(reader)['epoch'] != notifier._notification_epoch:
            raise StorageError('storage.notification_worker_fenced')
        before = graph.project_mutation_token()
        candidates = scheduled(reader, list(channels), now)
    if not candidates:
        return jobs, outcomes
    with notifier.graph.transaction() as raw:
        tx = DecisionGraph(raw.conn, raw.scope, raw.project, project_only=True)
        if epoch(tx)["epoch"] != notifier._notification_epoch:
            raise StorageError("storage.notification_worker_fenced")
        if graph.project_mutation_token() != before:
            return jobs, outcomes
        for schedule in candidates:
            decision_id, channel_id = schedule.payload.get("decision"), schedule.payload["channel"]
            recipient = recipient_key(schedule.payload)
            key = (decision_id, channel_id, recipient)
            if key in seen:
                continue
            seen.add(key)
            decision = tx.get(decision_id) if decision_id else None
            reason = ("missing" if decision is None or decision.type != "Decision" else
                      "answered_or_superseded" if any(tx.neighbors(decision.id, edge_type=kind, direction="in")
                                                      for kind in ("answers", "supersedes")) else None)
            if reason:
                payload = {"effect": "decision_push_suppressed", "channel": channel_id, "decision": decision_id,
                           "reason": reason, "schedule_receipt_id": schedule.id, "attempted_at": now, **_scope(schedule)}
                if decision is not None and decision.type == "Decision":
                    payload["title"] = decision.payload.get("title")
                receipt = tx.put_node("Receipt", payload, {"creator": "agentos"})
                if reason != "missing":
                    tx.put_edge(receipt.id, decision.id, "receipt_of")
                outcomes.append({"channel": channel_id, "decision": decision_id, "ok": False,
                                 "suppressed": True, "reason": reason, **_scope(schedule)})
                continue
            channel = channels[channel_id]
            entry = (schedule, channel, decision, schedule.payload["fire_at"])
            target = mission_approval_target(tx, decision) if notification_tier_for_decision(decision) == TIER_NEEDS_YOU else None
            if target is None:
                singles.append(entry)
            else:
                mission, creator = target
                groups.setdefault((recipient, creator, channel_id), []).append((*entry, mission))
        for (_, creator, channel_id), entries in groups.items():
            if len(entries) < 2:
                singles.extend(entry[:4] for entry in entries)
                continue
            notification, members, _, payload = prepare(channels[channel_id], creator, entries, now)
            payload["recovery_epoch"] = notifier._notification_epoch
            payload.update(_scope(entries[0][0]))
            attempt = tx.put_node("Receipt", payload, {"creator": "agentos"})
            for member in members:
                tx.put_edge(attempt.id, member["decision"], "receipt_of")
            jobs.append((channels[channel_id], attempt, notification))
            break
        selected = [] if jobs else sorted(singles, key=lambda entry: (entry[3], entry[0].id))[:1]
        for schedule, channel, decision, _ in selected:
            attempt = tx.put_node("Receipt", {"effect": "notification_attempt", "channel": channel.channel_id,
                "decision": decision.id, "title": decision.payload.get("title"), "schedule_receipt_id": schedule.id,
                "attempted_at": now, "recovery_epoch": notifier._notification_epoch, **_scope(schedule)},
                {"creator": "agentos"})
            tx.put_edge(attempt.id, decision.id, "receipt_of")
            jobs.append((channel, attempt, decision))
    return jobs, outcomes


def _scope(receipt):
    """The recipient field a schedule passes to its attempt and outcome."""
    return {"recipient": receipt.payload["recipient"]} if "recipient" in receipt.payload else {}


def provider_call(channel, target, batch, scope):
    """The one provider call for an attempt; a recipient-scoped attempt only
    ever reaches that recipient's devices, or fails without a send."""
    if not scope:
        return channel.deliver_notification(target) if batch else channel.deliver(target)
    from agentos.notification_decision import recipient_scoped
    if not recipient_scoped(channel):
        raise ValueError("notification.recipient_delivery_unsupported")
    return (channel.deliver_notification_to(target, scope["recipient"]) if batch
            else channel.deliver_to(target, scope["recipient"]))


def deliver_job(notifier, channel, attempt, target, now):
    from agentos.notification_digest import dispatch
    from agentos.notification_approval import outcome_payload
    from .notification_delivery import invoke, outcome
    payload = attempt.payload
    batch = payload["effect"] == "approval_batch_attempt"
    scope = _scope(attempt)
    waiting = ({"channel": channel.channel_id, "ok": None, "pending": True,
                "episode_id": payload["episode_id"], "provider_item_id": payload["provider_item_id"],
                "attempt_receipt_id": attempt.id, "member_count": payload["count"], "members": payload["members"]}
               if batch else {"channel": channel.channel_id, "decision": target.id, "ok": None, "scheduled": True})
    waiting.update(scope)

    def send():
        return invoke(notifier.graph, attempt, lambda: provider_call(channel, target, batch, scope))

    def complete(result, error, _view=None):
        if not batch:
            notifier._record_notification_outcome(channel=channel, target=target, result=result, error=error,
                attempted_at=now, attempt_receipt_id=attempt.id, title=target.payload.get("title"), decision_id=target.id)
            return waiting
        normalized, ok, status, retry_header = notifier._delivery_result(result, error)
        receipt = outcome(notifier.graph, {**outcome_payload(channel, attempt.id, payload["creator"],
            payload["episode_id"], payload["provider_item_id"], payload["members"], now, normalized, ok, retry_header),
            **scope})
        return {**{key: value for key, value in waiting.items() if key != "pending"},
                "ok": receipt.payload["ok"], "receipt_id": receipt.id,
                **({"status": status} if status is not None else {})}

    return dispatch(notifier, channel, f"decision:{attempt.id}", send, complete, waiting, native=True)


def flush(notifier, now):
    outcomes = []
    for _ in range(1000):
        jobs, suppressed = reserve(notifier, now)
        outcomes.extend(suppressed)
        if not jobs:
            break
        channel, attempt, target = jobs[0]
        outcomes.append(deliver_job(notifier, channel, attempt, target, now))
    return outcomes
