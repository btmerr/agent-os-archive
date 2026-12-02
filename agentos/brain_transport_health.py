"""Classify Brain turn failures and track durable per-transport health.

A failed Brain turn is either a *reasoning* failure (the model's proposal or
protocol reply was malformed, or the same failure repeated with no progress)
or a non-reasoning *quota* / *auth* / *transport* failure. Reasoning failures
are a model-content problem no transport switch would fix, so they never
count toward the consecutive-failure streak this module tracks, and never
trigger failover.

``classify_brain_turn_failure`` is pure: it reuses ``engine_quota``'s family
and reset-time parsing for the quota bucket, applies one narrow auth-signature
check scoped to Brain turn failures (not a general-purpose classifier — see
AGENTS.md), and otherwise falls back to a generic transport bucket.

``record_transport_turn_outcome`` / ``transport_failure_streak`` mirror
``engine_health.py``'s ``record_planning_schema_event`` /
``learned_planning_ineligible_engines`` pair: one durable Event kind carries
the observed outcome and the consecutive-failure streak computed against the
prior recorded outcome for that transport; the streak is the only thing
callers read back, never replayed history.
"""

from __future__ import annotations

import re
import time

from .engine_quota import classify_engine_quota

TRANSPORT_TURN_EVENT_KIND = "brain.transport_turn_outcome"
TRANSPORT_FAILOVER_EVENT_KIND = "brain.transport_failover"
TRANSPORT_FAILURE_THRESHOLD = 3

# Oracle protocol/content codes and BrainError schema-rejection codes (all
# "brain.*") are reasoning-shaped: the model's reply, not the transport, was
# the problem. "brain.turn_no_progress" / "brain.action_no_progress" — the
# repeated-fingerprint no-progress codes _record_turn_feedback assigns —
# fall under the "brain." prefix and are reasoning-shaped for the same
# reason: repeating an identical rejected proposal is a model-content loop,
# not evidence the transport itself is unhealthy.
_REASONING_ORACLE_CODES = frozenset({
    "oracle.turn_reported_failure",
    "oracle.final_message_missing",
    "oracle.reply_not_json",
    "oracle.request_schema_invalid",
    "oracle.reply_schema_invalid",
    "oracle.request_schema_rejected",
})

# Scoped narrowly to Brain turn failures — not a general-purpose auth/network
# classifier for other engines or the canary system.
_AUTH_SIGNATURE = re.compile(
    r"(?i)\b(?:401|403|unauthorized|invalid[_ -]?api[_ -]?key|"
    r"authentication[_ -]?failed|not[_ -]?logged[_ -]?in|"
    r"please\s+(?:re-?)?log\s*in|invalid[_ -]?grant|token\s+expired|"
    r"session\s+expired|permission\s+denied|forbidden|credential(?:s|"
    r"[_ -]?(?:invalid|missing|expired))?)\b"
)


def _oracle_detail_text(detail: object) -> tuple[int | None, str | None]:
    """Return (exit_code, text) from an ``oracle.turn_failed``-shaped detail."""
    if not isinstance(detail, dict):
        return None, None
    exit_code = detail.get("exit")
    parts = [
        value for value in (detail.get("stderr"), detail.get("stream"))
        if isinstance(value, str) and value
    ]
    return exit_code, " ".join(parts) if parts else None


def _is_reasoning_code(code: str) -> bool:
    return code.startswith("brain.") or code in _REASONING_ORACLE_CODES


def _failure_text(error: object) -> tuple[int | None, str]:
    detail = getattr(error, "detail", None)
    exit_code, text = _oracle_detail_text(detail)
    if not text:
        fallback = detail if detail is not None else error
        text = fallback if isinstance(fallback, str) else str(fallback)
    return exit_code, text


def turn_failure_quota(
    error: object, engine: str, now: float | None = None,
) -> dict[str, object] | None:
    """The provider-capacity observation a failed Oracle turn carries.

    Returns ``engine_quota``'s normalized observation (never provider text)
    when the failure is a quota, usage, or rate limit, else ``None``.
    Reasoning-shaped failures never classify as capacity.
    """
    if _is_reasoning_code(str(getattr(error, "code", "") or "")):
        return None
    exit_code, text = _failure_text(error)
    clock = time.time() if now is None else float(now)
    return classify_engine_quota(
        str(engine), succeeded=False, exit_code=exit_code,
        stderr_tail=text, source="execution", observed_at=clock,
    )


def classify_brain_turn_failure(
    error: object, transport: str, now: float | None = None,
) -> dict[str, object]:
    """Bucket one failed Brain turn as quota / auth / transport / reasoning.

    ``error`` is the OracleError or BrainError (or, for a raw transport
    exception, any ``Exception``) that failed the turn. Only ``.code`` and
    ``.detail`` are read, duck-typed, so tests may pass a lightweight double.
    """
    code = str(getattr(error, "code", "") or "")
    if _is_reasoning_code(code):
        return {
            "class": "reasoning", "error_class": None,
            "family": None, "reset_at": None, "code": code,
        }
    quota = turn_failure_quota(error, transport, now=now)
    if quota is not None:
        family = str(quota["family"])
        return {
            "class": "quota", "error_class": family, "family": family,
            "reset_at": quota.get("cooldown_until"), "code": code,
        }
    if _AUTH_SIGNATURE.search(_failure_text(error)[1]):
        return {
            "class": "auth", "error_class": "auth",
            "family": None, "reset_at": None, "code": code,
        }
    return {
        "class": "transport", "error_class": code or "transport",
        "family": None, "reset_at": None, "code": code,
    }


def _turn_outcome_events(graph, transport: str, *, repo_root: str, limit: int):
    transport = str(transport)
    repo_root = str(repo_root)
    return [
        node for node in graph.events_matching(
            kind=TRANSPORT_TURN_EVENT_KIND, limit=limit)
        if node.payload.get("transport") == transport
        and node.payload.get("repo_root") == repo_root
    ]


def latest_transport_turn_outcome(
    graph, transport: str, *, repo_root: str,
) -> dict | None:
    """Newest recorded turn outcome for one transport, or ``None``."""
    events = _turn_outcome_events(graph, transport, repo_root=repo_root, limit=1000)
    return dict(events[0].payload) if events else None


def transport_failure_streak(graph, transport: str, *, repo_root: str) -> int:
    """Current consecutive non-reasoning-failure count for one transport."""
    latest = latest_transport_turn_outcome(graph, transport, repo_root=repo_root)
    return int(latest.get("consecutive_failures") or 0) if latest else 0


def record_transport_turn_outcome(
    graph, transport: str, *, repo_root: str, passed: bool,
    error_class: str | None = None, reset_at: float | None = None,
    code: str | None = None, observed_at: float | None = None,
):
    """Append one durable non-reasoning turn outcome for one transport.

    The consecutive-failure streak is computed against this transport's prior
    recorded outcome: a recorded pass resets it to zero, a recorded failure
    extends it. Reasoning failures never call this — callers only record
    quota / auth / transport outcomes, so the streak only ever reflects
    non-reasoning turn health.
    """
    transport = str(transport)
    prior_streak = transport_failure_streak(graph, transport, repo_root=repo_root)
    streak = 0 if passed else prior_streak + 1
    payload = {
        "kind": TRANSPORT_TURN_EVENT_KIND,
        "transport": transport,
        "repo_root": str(repo_root),
        "passed": bool(passed),
        "consecutive_failures": streak,
        "observed_at": (
            float(observed_at) if observed_at is not None else time.time()),
        **({"error_class": error_class} if error_class else {}),
        **({"reset_at": float(reset_at)} if reset_at is not None else {}),
        **({"code": code} if code else {}),
    }
    event = graph.put_node("Event", payload, {"creator": "agentos"})
    return event, {**payload, "event_id": event.id}
