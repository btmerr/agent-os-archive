"""Consumer-facing Operator Brain status projection.

The Brain's graph and driver expose mechanical facts.  This module turns those
facts into one bounded product contract shared by web and native clients so
each surface does not invent its own meaning for "idle", "working", or
"waiting".
"""

from __future__ import annotations

import time
from collections.abc import Mapping, Sequence
from typing import Any

from . import brain_autopilot, brain_trust


CONTRACT_VERSION = 2

_FAILURE_STATES = frozenset({
    "denied", "error", "failure", "rejected", "stale",
})


def _text(value: object, fallback: str = "") -> str:
    normalized = " ".join(str(value or "").split())
    return normalized or fallback


def combined_error(primary: str | None, secondary: str | None) -> str | None:
    """Prefer a role read error without adding policy to the server branch."""
    return primary or secondary


def _plural(count: int, singular: str, plural: str | None = None) -> str:
    return f"{count} {singular if count == 1 else (plural or singular + 's')}"


def _build_target(active_builds: Sequence[Mapping[str, Any]]) -> dict | None:
    if not active_builds:
        return None
    build = active_builds[0]
    build_id = _text(build.get("id"))
    return {
        "kind": "build",
        "id": build_id,
        "label": _text(build.get("title"), "Current Build"),
        "state": _text(build.get("state")),
    }


def _pending_authorization(
    entries: Sequence[Mapping[str, Any]], goal: Mapping[str, Any] | None,
) -> Mapping[str, Any] | None:
    goal_id = goal.get("id") if goal else None
    return next((
        entry for entry in reversed(entries)
        if entry.get("kind") == "authorization"
        and entry.get("answered") is False
        # An approval card bound to an earlier Goal cannot block this one.
        and not (goal_id and entry.get("standing_intent_id")
                 and entry["standing_intent_id"] != goal_id)
    ), None)


def _updated_at(
    last: Mapping[str, Any], entries: Sequence[Mapping[str, Any]],
    goal: Mapping[str, Any] | None,
) -> str | None:
    if last.get("at"):
        return str(last["at"])
    for entry in reversed(entries):
        if entry.get("created_at"):
            return str(entry["created_at"])
    if goal and goal.get("updated_at"):
        return str(goal["updated_at"])
    return None


def _next_items(
    *, goal: Mapping[str, Any] | None, active_build_count: int,
    queued_follow_up_count: int, queued_steer_count: int,
    earlier_decisions: Sequence[Mapping[str, Any]] = (),
) -> list[dict]:
    items = []
    queued = queued_follow_up_count + queued_steer_count
    if queued:
        parts = []
        if queued_follow_up_count:
            parts.append(_plural(queued_follow_up_count, "follow-up"))
        if queued_steer_count:
            parts.append(_plural(queued_steer_count, "approach change"))
        items.append({
            "id": "queued-instructions",
            "kind": "queue",
            "title": (
                "Queued after this Build" if active_build_count
                else "Queued for Brain"
            ),
            "detail": " · ".join(parts),
            "trailing": str(queued),
            "count": queued,
        })
    if goal:
        status = _text(goal.get("status"), "active").capitalize()
        items.append({
            "id": "standing-goal",
            "kind": "goal",
            "title": "Standing goal",
            "detail": _text(goal.get("statement"), "No goal statement"),
            "trailing": status,
            "target_id": goal.get("id"),
        })
    if earlier_decisions:
        items.append({
            "id": "earlier-decisions",
            "kind": "earlier_decisions",
            "title": "Open from earlier work",
            "detail": _text(
                earlier_decisions[0].get("title")
                or earlier_decisions[0].get("question"),
                "Owner decision"),
            "trailing": str(len(earlier_decisions)),
            "count": len(earlier_decisions),
        })
    return items


def _recent_items(entries: Sequence[Mapping[str, Any]]) -> list[dict]:
    recent = []
    for entry in reversed(entries):
        if entry.get("role") != "brain":
            continue
        if (entry.get("kind") == "authorization"
                and entry.get("answered") is False):
            continue
        title = _text(
            entry.get("summary") or entry.get("text"), "Brain update")
        detail = _text(
            entry.get("result") or entry.get("state_label")
            or entry.get("reason") or entry.get("consequence"))
        if detail.casefold() == title.casefold():
            detail = ""
        recent.append({
            "id": _text(entry.get("id")),
            "kind": _text(entry.get("kind"), "update"),
            "title": title,
            "detail": detail,
            "status": _text(entry.get("status") or entry.get("state_label")),
            "at": entry.get("created_at"),
        })
        if len(recent) == 3:
            break
    return recent


def transport_quota(
    graph, transport: str, repo_root: str, *, now: float | None = None,
) -> dict | None:
    """The transport's standing quota outage: its newest recorded turn
    failed on a provider capacity limit, the provider's stated reset (if
    any) is still ahead, and the observation is fresh. Never raises."""
    if graph is None or not transport:
        return None
    try:
        from . import brain_transport_health, engine_quota
        latest = brain_transport_health.latest_transport_turn_outcome(
            graph, transport, repo_root=repo_root)
    except Exception:
        return None
    clock = time.time() if now is None else float(now)
    if (not latest or latest.get("passed")
            or latest.get("error_class") not in engine_quota.QUOTA_FAMILIES):
        return None
    reset_at = latest.get("reset_at")
    observed = float(latest.get("observed_at") or 0.0)
    if reset_at is not None and float(reset_at) <= clock:
        return None
    if reset_at is None and clock - observed > engine_quota.QUOTA_MAX_AGE_SECONDS:
        return None
    return {"transport": str(transport), "error_class": latest["error_class"],
            "reset_at": float(reset_at) if reset_at is not None else None,
            "observed_at": observed}


def _now_projection(
    *, enabled: bool, error: str | None, goal: Mapping[str, Any] | None,
    last: Mapping[str, Any], active_builds: Sequence[Mapping[str, Any]],
    entries: Sequence[Mapping[str, Any]], queued_count: int,
    open_decisions: Sequence[Mapping[str, Any]],
    quota: Mapping[str, Any] | None = None,
) -> dict:
    updated_at = _updated_at(last, entries, goal)
    target = _build_target(active_builds)
    pending = _pending_authorization(entries, goal)
    status = _text(last.get("status"), "idle").lower()

    def result(
        state: str, tone: str, label: str, headline: str, summary: str,
        *, action: dict | None = None, current_target: dict | None = target,
        detail: str | None = None,
    ) -> dict:
        return {
            "state": state,
            "tone": tone,
            "label": label,
            "headline": headline,
            "summary": summary,
            "updated_at": updated_at,
            "requires_action": action is not None,
            "primary_action": action,
            "target": current_target,
            **({"detail": detail} if detail else {}),
        }

    if not enabled:
        if error:
            return result(
                "unavailable", "danger", "Unavailable",
                "Brain is unavailable",
                "Brain could not start. Check Brain settings, then try again.",
                action={"kind": "open_settings", "label": "Open Brain settings"},
                current_target=None, detail=error,
            )
        return result(
            "off", "neutral", "Off", "Brain is off",
            "Enable Brain in Settings when you want it to watch this goal.",
            action={"kind": "open_settings", "label": "Open Brain settings"},
            current_target=None,
        )

    blocking = [decision for decision in open_decisions
                if decision.get("kind") != brain_trust.RATIFICATION_KIND]
    if blocking:
        decision = blocking[0]
        decision_id = _text(decision.get("decision_id"))
        return result(
            "needs_you", "attention", "Needs you", "Decision needed",
            _text(decision.get("question") or decision.get("title"),
                  "Agent OS needs your decision before it can continue."),
            action={
                "kind": "review_decision", "label": "Review decision",
                "target_id": decision_id,
            },
            current_target={
                "kind": "decision", "id": decision_id,
                "label": _text(decision.get("title"), "Agent OS decision"),
            },
        )

    if pending is not None or status == "awaiting_human":
        source = pending or last
        decision_id = _text(source.get("id") or source.get("decision_id"))
        return result(
            "needs_you", "attention", "Needs you", "Approval needed",
            _text(source.get("reason") or source.get("text")
                  or source.get("report"),
                  "Brain needs your approval before it can continue."),
            action={
                "kind": "review_decision", "label": "Review approval",
                "target_id": decision_id,
            },
            current_target={
                "kind": "decision", "id": decision_id,
                "label": _text(source.get("action_label"), "Brain approval"),
            },
        )

    if error:
        return result(
            "unavailable", "danger", "Unavailable",
            "Brain could not read the current state",
            "Pull to refresh. Your standing goal and messages are preserved.",
            current_target=None, detail=error,
        )

    goal_status = _text(goal.get("status") if goal else "").lower()
    if quota and goal_status not in {"paused", "completed"}:
        transport = _text(quota.get("transport"), "The Brain's transport")
        return result(
            "quota", "attention", "Out of quota",
            f"{transport} has hit its usage limit",
            "Brain resumes on its own when the limit resets. The goal, its "
            "queue, and every idea stay exactly as they are.",
            current_target=target,
            detail=_text(quota.get("error_class")) or None,
        )

    if goal_status == 'active' and status not in _FAILURE_STATES:
        if target and target['state'] == 'DRAFT_READY':
            return result('watching', 'progress', 'Awaiting merge', 'Pull request ready',
                          'The verified draft is awaiting the native merge path. It is not deployed yet.')
        if (last.get('status_brief') or {}).get('next_action', {}).get('code') == 'verify_deployment':
            return result('watching', 'progress', 'Checking deployment', 'Merge recorded',
                          'The goal still needs confirmation of the deployed result.')

    if status in {"sensing", "working"}:
        if target:
            return result(
                "working", "progress", "Working",
                "Checking the latest Build",
                f"Brain is reviewing {target['label']} and will update this "
                "view when the Build changes.",
            )
        return result(
            "working", "progress", "Working",
            "Checking the latest state",
            "Brain is comparing the standing goal with the latest Agent OS state.",
            current_target=None,
        )

    if status in _FAILURE_STATES:
        return result(
            "problem", "danger", "Couldn’t finish",
            "Brain couldn’t finish its last check",
            _text(last.get("report"),
                  "Open Full activity for details before trying again."),
            current_target=target,
            detail=_text(last.get("code") or last.get("error")) or None,
        )

    if active_builds:
        if queued_count:
            return result(
                "waiting", "progress", "Waiting",
                "Waiting for the current Build",
                f"{_plural(queued_count, 'queued instruction')} will be "
                "considered after it finishes.",
            )
        return result(
            "watching", "progress", "Watching",
            "Watching the current Build",
            "Brain will re-check when the Build state changes.",
        )

    if goal_status == "paused":
        return result(
            "paused", "neutral", "Paused", "Standing goal paused",
            "Brain will keep the goal and its history, but will not act on it.",
            action={"kind": "resume_goal", "label": "Resume goal"},
            current_target=None,
        )
    if goal_status == "completed":
        return result(
            "completed", "positive", "Completed", "Goal completed",
            "No Build needs attention. The completed goal remains in history.",
            current_target=None,
        )
    if goal is None:
        return result(
            "ready", "neutral", "Ready", "Ready for a standing goal",
            "Set the outcome Brain should keep watching, or send it a message.",
            action={"kind": "set_goal", "label": "Set standing goal"},
            current_target=None,
        )
    if status == "reported" and _text(last.get("report")):
        return result(
            "reported", "neutral", "Latest check",
            "Brain finished its latest check",
            _text(last.get("report"))[:500],
            current_target=None,
        )
    return result(
        "caught_up", "neutral", "Caught up", "No Build is active",
        "Brain checked the current goal and Builds. Review its latest update "
        "for any owner step, or wait for Agent OS to change.",
        current_target=None,
    )


def brain_dashboard(
    *, enabled: bool, error: str | None = None,
    goal: Mapping[str, Any] | None = None,
    last: Mapping[str, Any] | None = None,
    active_builds: Sequence[Mapping[str, Any]] = (),
    queued_follow_up_count: int = 0, queued_steer_count: int = 0,
    entries: Sequence[Mapping[str, Any]] = (),
    open_decisions: Sequence[Mapping[str, Any]] = (),
    quota: Mapping[str, Any] | None = None,
) -> dict:
    """Return the stable ``Now / Next / Recent`` Brain product contract."""
    safe_last = last if isinstance(last, Mapping) else {}
    safe_entries = [entry for entry in entries
                    if isinstance(entry, Mapping)]
    safe_builds = [build for build in active_builds
                   if isinstance(build, Mapping)]
    safe_decisions = [decision for decision in open_decisions
                      if isinstance(decision, Mapping)]
    # Decisions left from an earlier Goal must not displace this Goal's
    # progress in Now; they stay listed under Next.
    current_decisions = [decision for decision in safe_decisions
                         if decision.get("current_goal", True) is not False]
    earlier_decisions = [decision for decision in safe_decisions
                         if decision.get("current_goal", True) is False]
    follow_ups = max(0, int(queued_follow_up_count or 0))
    steers = max(0, int(queued_steer_count or 0))
    queued = follow_ups + steers
    now = _now_projection(
        enabled=bool(enabled), error=_text(error) or None, goal=goal,
        last=safe_last, active_builds=safe_builds,
        entries=safe_entries, queued_count=queued,
        open_decisions=current_decisions, quota=quota,
    )
    if quota:
        # Every state carries the outage line, so a paused goal still says
        # "codex is out of quota" next to its Resume button.
        now["quota"] = dict(quota)
    return {
        "contract_version": CONTRACT_VERSION,
        "now": now,
        "next": _next_items(
            goal=goal, active_build_count=len(safe_builds),
            queued_follow_up_count=follow_ups,
            queued_steer_count=steers,
            earlier_decisions=earlier_decisions,
        ),
        "recent": _recent_items(safe_entries),
    }


def brain_status(
    *, brain=None, graph=None, last: Mapping[str, Any] | None = None,
    mode: str | None = None, error: str | None = None,
) -> dict:
    """Collect the runtime facts consumed by the shared dashboard contract."""
    if brain is None:
        return {
            "enabled": False,
            **({"mode": mode} if mode else {}),
            **({"error": error} if error else {}),
            "dashboard": brain_dashboard(enabled=False, error=error),
        }
    projection_error = None
    try:
        goal = brain.standing_intent()
        active_builds = brain.active_builds()
        queued = brain.queued_instruction_counts()
        follow_ups = queued["follow_up"]
        steers = queued["steer"]
        active_branch = brain.active_branch()
        projected_decisions = brain.open_decisions()
        open_decisions = (
            sorted((item for item in projected_decisions
                    if isinstance(item, Mapping)),
                   key=lambda item: item.get("current_goal") is False)
            if isinstance(projected_decisions, (list, tuple)) else [])
    except Exception as exc:
        projection_error = _text(exc)[:500]
        goal, active_builds, follow_ups, steers, active_branch, open_decisions = (
            None, [], 0, 0, None, [])
    try:
        from .brain import BRAIN_EPOCH, thread_view
        entries = thread_view(
            graph, brain.repo_root, limit=40,
            same_repository=brain._same_repository,
            brain_epoch=BRAIN_EPOCH,
            agent_role=getattr(brain, "role", None),
        ) if graph is not None else []
    except Exception as exc:
        projection_error = _text(exc)[:500]
        entries = []
    try:
        transport = (
            brain.active_transport_name()
            if hasattr(brain, "active_transport_name")
            else brain.transport_name
        )
    except Exception as exc:
        projection_error = _text(exc)[:500]
        transport = brain.transport_name
    quota = transport_quota(graph, transport, brain.repo_root)
    status = {
        "enabled": True,
        **({"mode": mode} if mode else {}),
        "transport": transport,
        **({"quota": quota} if quota else {}),
        "model": brain.model,
        "effort": brain.effort,
        "repo_root": brain.repo_root,
        "autopilot": brain_autopilot.status(brain),
        "goal": goal,
        "standing_intent": goal,
        "has_active_mission": bool(active_builds),
        "active_build_count": len(active_builds),
        "queued_follow_up_count": follow_ups,
        "queued_steer_count": steers,
        "active_branch": active_branch,
        "open_decision_count": len(open_decisions),
        "first_open_decision": (
            {key: open_decisions[0].get(key) for key in (
                "decision_id", "mission_id", "idea_id", "kind", "title")
             if open_decisions[0].get(key) is not None}
            if open_decisions else None),
        "error": projection_error,
        "last": last,
    }
    status["dashboard"] = brain_dashboard(
        enabled=True, error=projection_error, goal=goal, last=last,
        active_builds=active_builds, queued_follow_up_count=follow_ups,
        queued_steer_count=steers, entries=entries,
        open_decisions=open_decisions, quota=quota,
    )
    return status


__all__ = [
    "CONTRACT_VERSION", "brain_dashboard", "brain_status", "combined_error",
]


#: Newest entries per role in one thread read; older pages are fetched with ``before``.
BRAIN_THREAD_PAGE = 60
BRAIN_THREAD_PAGE_MAX = 500
#: Cockpit polling reuses a status projection this young.
BRAIN_STATUS_CACHE_SECONDS = 5.0


def _brain_thread_query_or_400(request, parsed):
    """The thread query, or None after answering 400 for a bad value."""
    try:
        return brain_thread_query(parsed)
    except ValueError:
        request._send_json({"error": "brain.thread_query_invalid",
                            "detail": "limit 1-500, role assistant|operator, before an entry id"}, status=400)
        return None


def brain_thread_query(parsed) -> dict:
    """``limit``, ``before`` and ``role`` from a thread request; ValueError on a bad value."""
    from urllib.parse import parse_qs
    import re
    query = parse_qs(parsed.query)
    limit = int((query.get("limit") or [BRAIN_THREAD_PAGE])[0])
    before = (query.get("before") or [None])[0]
    role = (query.get("role") or [None])[0]
    if not 1 <= limit <= BRAIN_THREAD_PAGE_MAX or role not in (None, "assistant", "operator") or (
            before is not None and not re.fullmatch(r"[0-9A-Za-z]{1,64}", before)):
        raise ValueError("brain.thread_query_invalid")
    return {"limit": limit, "before": before, "role": role}
