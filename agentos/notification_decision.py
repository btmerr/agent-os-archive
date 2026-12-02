"""Shared receipt payloads for Decision hold-down and routine digest routing."""

import json
import re
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo


def parse_quiet_hours(value):
    """Return start/end minutes, or None when disabled; reject empty windows."""
    if value == "":
        return None
    if not isinstance(value, str) or not re.fullmatch(
            r"(?:[01][0-9]|2[0-3]):[0-5][0-9]-(?:[01][0-9]|2[0-3]):[0-5][0-9]", value):
        raise ValueError("expected HH:MM-HH:MM")
    start, end = (int(part[:2]) * 60 + int(part[3:]) for part in value.split("-"))
    if start == end:
        raise ValueError("quiet window must have distinct start and end")
    return start, end


def _boundary_epoch(day, minutes, zone, *, end=False):
    """Use the outer folds; advance a nonexistent wall time through its gap."""
    wall = datetime.combine(day, time(minutes // 60, minutes % 60))
    candidates = [wall.replace(tzinfo=zone, fold=fold).timestamp() for fold in (0, 1)]
    valid = [stamp for stamp in candidates
             if datetime.fromtimestamp(stamp, zone).replace(tzinfo=None) == wall]
    if valid:
        return max(valid) if end else min(valid)
    return max(candidates)


def quiet_hours_status(now, window, timezone):
    """Return (active, next boundary epoch), using start-inclusive intervals.

    Repeated wall times are quiet through both folds. A boundary in a DST
    gap advances by the gap (02:30 becomes 03:30 on a one-hour spring jump).
    """
    parsed = parse_quiet_hours(window)
    if parsed is None:
        return False, None
    start, end = parsed
    zone = ZoneInfo(timezone)
    today = datetime.fromtimestamp(now, zone).date()
    intervals = []
    for offset in (-1, 0, 1):
        day = today + timedelta(days=offset)
        finish = day + timedelta(days=int(end < start))
        intervals.append((_boundary_epoch(day, start, zone),
                          _boundary_epoch(finish, end, zone, end=True)))
    for begin, finish in intervals:
        if begin <= now < finish:
            return True, finish
    return False, min(begin for begin, _ in intervals if begin > now)


def quiet_hours_end(now, window, timezone):
    """Return the active quiet window's end, or None outside the window."""
    active, boundary = quiet_hours_status(now, window, timezone)
    return boundary if active else None


def digest_release_at(enqueued_at, window, timezone):
    """First quiet-window end after enqueue, including members queued before it."""
    active, boundary = quiet_hours_status(enqueued_at, window, timezone)
    if active or boundary is None:
        return boundary
    return quiet_hours_end(boundary, window, timezone)


def configured_quiet_hours():
    from . import policy
    return (policy.get_string("notify.quiet_hours"),
            policy.get_string("notify.quiet_hours_timezone"))


def recipient_quiet_hours(operational_path, workspace, person):
    """One recipient's saved window and timezone, each inheriting notify.* when unset."""
    from .push import effective_notification_preferences
    values, _ = effective_notification_preferences(operational_path, workspace, person)
    return values["quiet_hours"], values["quiet_hours_timezone"]


def recipient_scoped(channel):
    """Whether the channel's class declares per-recipient delivery.

    Read from the class: a unittest Mock synthesizes every instance
    attribute, and an injected generic channel keeps the installation-wide
    schedule and its ``deliver``/``deliver_notification`` contract.
    """
    return getattr(type(channel), "recipient_scoped", False) is True


def recipient_key(payload):
    """A receipt's recipient as a hashable key, or None when Decision-wide.

    A present but malformed recipient stays scoped (and undeliverable), so it
    can never stand for every recipient.
    """
    if "recipient" not in payload:
        return None
    return json.dumps(payload["recipient"], sort_keys=True, default=repr)


def decision_fire_time(decision, now, tier, delay, window, timezone):
    """Quiet NEEDS-YOU pushes end at the boundary, even across hold-down."""
    if tier == "NEEDS-YOU" and decision.payload.get("owner_required") is not True:
        boundary = quiet_hours_end(now, window, timezone)
        if boundary is not None:
            return boundary
    return float(now) + float(delay)


def scheduled(decision, channel, now, tier, delay, *,
              operational_path=None, workspace=None, person=None):
    """Installation-wide schedule, or one bound to a complete recipient identity.

    Supplying any of operational_path, workspace or person scopes the schedule
    to that recipient's effective preferences and requires all three.
    """
    identity = (operational_path, workspace, person)
    scoped = any(part is not None for part in identity)
    if scoped:
        if operational_path is None or not all(
                isinstance(part, str) and part.strip() for part in (workspace, person)):
            raise ValueError("recipient schedules need operational_path, workspace and person")
        window, timezone = recipient_quiet_hours(*identity)
    else:
        window, timezone = configured_quiet_hours()
    fire_at = decision_fire_time(decision, now, tier, delay, window, timezone)
    payload = {"effect": "decision_push_scheduled", "channel": channel.channel_id,
            "decision": decision.id, "tier": tier, "scheduled_at": float(now),
            "fire_at": fire_at, "title": decision.payload.get("title")}
    if scoped:
        payload["recipient"] = {"workspace": workspace, "person": person}
    if (tier == "NEEDS-YOU" and decision.payload.get("owner_required") is not True
            and quiet_hours_end(now, window, timezone) is not None):
        payload.update(deferred_until=fire_at, quiet_hours=True)
    return payload


def queued(decision, channel, now):
    from .attention import build_decision_notification_payload
    return {"effect": "state_notification", "channel": channel.channel_id, "decision": decision.id,
            "state": "DECISION", "transition": decision.id, "member_id": f"decision:{decision.id}",
            "title": decision.payload.get("title"), "event_class": "decision", "enqueued_at": now,
            "queued": True, "notification_payload": build_decision_notification_payload(decision)}
