"""Shared digest presentation and delivery; storage owns the native claim."""

import hashlib


def prepare(graph, channel, pending, now, extra=None):
    from .attention import render_digest, EFFECT_NOTIFICATION_DIGEST_ATTEMPT
    digest = render_digest(pending)
    identity = hashlib.sha256((channel.channel_id + "\0" + "\0".join(
        str(member["member_id"]) for member in pending)).encode("utf-8")).hexdigest()
    digest.update(delivery_id=identity, delivery_semantics="single_attempt")
    members = [{key: member[key] for key in ("member_id", "receipt_id", "mission", "state", "transition")}
               for member in pending]
    attempt = graph.put_node("Receipt", {"effect": EFFECT_NOTIFICATION_DIGEST_ATTEMPT,
        "channel": channel.channel_id, "delivery_id": identity, "delivery_semantics": "single_attempt",
        "members": members, "count": len(members), "attempted_at": now, **(extra or {})}, {"creator": "agentos"})
    return attempt, digest, members


def flush(notifier, channel, pending, now, view):
    # The storage claim re-selects pending members in its own transaction;
    # ``pending`` and ``view`` stay for the Notifier._flush_channel signature.
    from .storage import notification_delivery as native
    prepared = native.reserve(notifier, channel, now, prepare)
    if prepared is None:
        return None
    attempt, digest, members = prepared

    def deliver():
        return native.invoke(notifier.graph, attempt, lambda: channel.deliver_notification(digest))

    def complete(result, error, completion_view=None):
        return notifier._record_digest_outcome(channel=channel, attempt_receipt_id=attempt.id,
            delivery_id=digest["delivery_id"], digest=digest, member_entries=members,
            flushed_at=now, result=result, error=error, view=completion_view)

    waiting = {"channel": channel.channel_id, "ok": None, "pending": True,
                "delivery_id": digest["delivery_id"], "delivery_semantics": "single_attempt",
                "attempt_receipt_id": attempt.id, "member_count": len(members), "members": members}
    return dispatch(notifier, channel, f"digest:{digest['delivery_id']}", deliver, complete, waiting, native=True)


def dispatch(notifier, channel, effort, deliver, complete, waiting, view=None, *, native=False):
    def finish(result, error, completion_view=None):
        from .storage.database import StorageError
        if native and isinstance(error, StorageError):
            raise error
        return complete(result, error, completion_view)
    if notifier._background_delivery(channel):
        notifier._worker(channel).submit(effort, deliver, finish)
        return waiting
    try:
        result, error = deliver(), None
    except BaseException as exc:
        result, error = None, exc
    outcome = finish(result, error, view)
    if error is not None and not isinstance(error, Exception):
        raise error
    return outcome


def flush_native(notifier, now):
    from .storage.notification_schedules import flush as flush_schedules
    outcomes = flush_schedules(notifier, now)
    for channel in notifier._digest_channels():
        outcome = flush(notifier, channel, None, now, None)
        if outcome is not None:
            outcomes.append(outcome)
    return outcomes
