"""Shared presentation for queued workflow-state notifications."""


def engine_alert(engine, episode, canary, remediation):
    from .engine_health import sanitize_canary_error
    display = engine.capitalize()
    return {"kind": "engine.unhealthy", "engine": engine, "episode": episode,
            "title": f"{display} engine needs attention",
            "why_now": f"{display}'s health canary failed. Only Builds selecting {display} remain gated. {remediation}",
            "options": [], "remediation": remediation,
            "failure_kind": str(canary.get("failure_kind") or "canary_failed")[:40],
            "canary_error": sanitize_canary_error(str(canary.get("error") or "canary failed"))}


def state_payload(mission, notification):
    from .attention import build_notification_payload, TIER_FYI
    from .payment_routes import engine_route
    from .product_copy import MISSION_STATE_COPY, build_message

    state = notification.get("state")
    state_text = str(state or "update")
    label, consequence = MISSION_STATE_COPY.get(
        state_text, ("Update", "Progress on the affected goal may remain pending."))
    goal = mission.payload.get("goal") or mission.id
    if state_text in ("FAILED", "RECOVERY_REQUIRED"):
        action, controls = "Resume the affected work", ("Review", "Resume")
        recommendation = "Review the failure and resume when it is safe."
    elif state_text == "DRAFT_READY":
        action, controls = "Review the result", ("Review", "Revise", "View result")
        recommendation = "Review the result and decide whether to revise it."
    else:
        action, controls = "Review the update", ("Review", "Defer")
        recommendation = "Review the current state and next safe action."
    mix = notification.get("engine_mix") or {}
    message = build_message(
        state={"FAILED": "couldnt_finish", "RECOVERY_REQUIRED": "couldnt_finish",
               "DRAFT_READY": "ready_to_review"}.get(state_text),
        levels={}, still_needed=[],
        routes={slot: engine_route(mix.get(slot))["kind"]
                for slot in ("planning", "execution", "review")},
        recovery={"next_action": {"kind": "review", "label": recommendation}}
                 if state_text in ("FAILED", "RECOVERY_REQUIRED") else None)
    return build_notification_payload(
        action=action, reason=notification.get("body") or notification.get("title"),
        consequence=consequence, recommendation=recommendation,
        affected_goal=goal, controls=controls,
        title=(f"{label}: {goal}" if state_text in MISSION_STATE_COPY
               else notification.get("title") or "Agent OS"), tier=TIER_FYI, message=message,
        mission=mission.id, state=state, transition=notification.get("transition"),
        event_class=str(notification.get("event_class") or state or "notification"))


def queued_state(mission, notification, channel, now):
    from .attention import member_identity
    state, transition = notification.get("state"), notification.get("transition")
    semantic = state_payload(mission, notification)
    payload = {"effect": "state_notification", "channel": channel, "mission": mission.id,
               "state": state, "transition": transition, "member_id": member_identity(mission.id, state, transition),
               "title": semantic["title"], "body": notification.get("body"),
               "notification_payload": semantic,
               "event_class": str(notification.get("event_class") or state or "notification"),
               "enqueued_at": now, "queued": True}
    if notification.get("workflow_effect_id") is not None:
        payload["workflow_effect_id"] = notification["workflow_effect_id"]
    return payload
