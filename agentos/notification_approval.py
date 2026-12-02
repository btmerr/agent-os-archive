"""Shared presentation and attempt payload for a mission-approval batch."""


def prepare(channel, creator, survivors, now):
    from .attention import approval_member_identity, _approval_batch_identity, render_approval_batch
    members = [{"decision": decision.id, "mission": mission.id, "schedule_receipt_id": schedule.id,
                "episode_id": approval_member_identity(mission.id, decision.id),
                "title": decision.payload.get("title") or mission.payload.get("goal")}
               for schedule, _channel, decision, _fire_at, mission in survivors]
    identity = _approval_batch_identity(channel.channel_id, creator, [entry["episode_id"] for entry in members])
    notification = render_approval_batch(members)
    notification.update(delivery_id=identity, episode_id=identity, provider_item_id=identity,
                        delivery_semantics="single_attempt")
    payload = {"effect": "approval_batch_attempt", "channel": channel.channel_id, "creator": creator,
               "episode_id": identity, "provider_item_id": identity, "delivery_semantics": "single_attempt",
               "count": len(members), "members": members, "attempted_at": now}
    return notification, members, identity, payload


def outcome_payload(channel, attempt_id, creator, episode_id, provider_item_id, members, now, normalized, ok, retry_header):
    return {"effect": "approval_batch", "channel": channel.channel_id, "creator": creator,
            "ok": ok, "attempt_receipt_id": attempt_id, "episode_id": episode_id,
            "provider_item_id": provider_item_id, "result": normalized, "members": members,
            "count": len(members), "flushed_at": now,
            **({"retry_after_observed": retry_header} if retry_header is not None else {})}
