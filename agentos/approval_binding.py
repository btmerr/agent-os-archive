"""Action-bound, fail-closed approval cards.

A Decision card's answer is a suspended decision bound to exactly one
executable action. The card (and the Answer that records it) carries the
SHA-256 digest of that action, an expiry, and the policy version it was
issued under. The code path that finally acts on the answer revalidates all
of it at that moment and refuses with a named code when anything moved:

- ``approval.binding_missing``   the card or answer carries no binding
- ``approval.digest_mismatch``   the action about to run is not the one bound
- ``approval.expired``           the card's expiry passed
- ``approval.policy_moved``      an authorizing policy value changed since issue
- ``approval.authority_revoked`` the answering principal's grant was revoked
- ``approval.governance_changed`` a governed configuration (role presets, MCP
  tool schemas, routing policy) changed since issue; checked at launch

Consuming once is structural at every site: a mission launches only from
APPROVED, a delivery card takes one attempt lease, and an answered card
is closed (``decision.already_answered``).

Every site keeps the binding it already had (mission digest and base commit,
reviewed head and pull request, Brain action event); this module only adds
the expiry and policy envelope around it and the one place that checks them.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Mapping

from . import policy as policy_mod
from .errors import ServiceError
from .ids import content_digest

TTL_POLICY_KEY = "approval.card_ttl_hours"
BINDING_FIELD = "approval_binding"

CODE_MISSING = "approval.binding_missing"
CODE_DIGEST = "approval.digest_mismatch"
CODE_EXPIRED = "approval.expired"
CODE_POLICY = "approval.policy_moved"
CODE_AUTHORITY = "approval.authority_revoked"
CODE_GOVERNANCE = "approval.governance_changed"


class ApprovalBindingError(ServiceError):
    """A named, fail-closed refusal to act on an approval."""


def _now(now: datetime | None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    return now if now.tzinfo else now.replace(tzinfo=timezone.utc)


def _stamp(value: datetime) -> str:
    return value.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def parse_time(value: object) -> datetime | None:
    """A UTC datetime from a recorded stamp, or None when it is not one."""
    if not isinstance(value, str) or not value:
        return None
    text = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def action_digest(action: Mapping[str, Any]) -> str:
    """One content digest over the exact action a card authorizes."""
    return content_digest(dict(action))


AMENDMENT_ACTION_KEYS = (
    "mission_id", "run_id", "original_digest", "effective_digest",
    "base_commit", "head_commit", "stats")


def amendment_action_digest(payload: Mapping[str, Any]) -> str:
    """The exact amendment an envelope card authorizes: one effective mission on one candidate."""
    return action_digest({key: payload.get(key) for key in AMENDMENT_ACTION_KEYS})


def issue(digest: str, *, now: datetime | None = None,
          expires_at: str | None = None) -> dict[str, str]:
    """The binding a card or answer records when it is issued.

    ``expires_at`` lets an Answer inherit the card's own deadline instead of
    starting a fresh window at answer time.
    """
    issued = _now(now)
    if expires_at is None:
        hours = policy_mod.get_int(TTL_POLICY_KEY)
        expires_at = _stamp(issued + timedelta(hours=hours))
    version = policy_mod.version()
    from .governance_config import snapshot
    return {
        "action_digest": str(digest),
        "issued_at": _stamp(issued),
        "expires_at": str(expires_at),
        "policy_event_id": version["event_id"],
        "policy_digest": version["digest"],
        "governance": snapshot(),
    }


def binding_of(node: Any) -> Mapping[str, Any] | None:
    """The binding recorded on a Decision or Answer node, or None."""
    payload = getattr(node, "payload", None) or {}
    binding = payload.get(BINDING_FIELD)
    return binding if isinstance(binding, Mapping) else None


def voided_by_policy_change(cards: Any, key: str) -> list[str]:
    """Open cards a change to authorizing policy ``key`` would void: each binds
    the current policy digest, and a moved authorizing value refuses it as
    approval.policy_moved (2026-10-29: a release-interval change voided the
    open approval cards)."""
    if not policy_mod.authorizing_key(key):
        return []
    current = str(policy_mod.version()["digest"])
    return [str(card.id) for card in cards
            if str((binding_of(card) or {}).get("policy_digest") or "") == current
            and not expired(binding_of(card))]


def stranded_by_policy_change(service: Any, key: str) -> list[str]:
    """Approved, unstarted missions whose live approval a policy change voids."""
    if not policy_mod.authorizing_key(key):
        return []
    from .projections import canonical_mission_rows
    current = str(policy_mod.version()["digest"])
    stranded = []
    for row in canonical_mission_rows(service.graph, states=("APPROVED",)):
        if row.get("run_id"):
            continue
        mission_id = str(row["mission_id"])
        mission = service.graph.require(mission_id)
        answer = service._delivery_approval(mission_id, mission.payload)
        binding = binding_of(answer)
        if (str((binding or {}).get("policy_digest") or "") == current
                and not expired(binding)):
            stranded.append(mission_id)
    return stranded


def legacy_binding(node: Any, *, digest: str) -> dict[str, str]:
    """A binding for an Answer recorded before bindings existed.

    Its window starts at the answer's own creation time, so the legacy tail
    closes itself one TTL after the change lands; there is no policy
    version to compare, and that gap is reported, not hidden.
    """
    created = parse_time(getattr(node, "created_at", None)) or _now(None)
    hours = policy_mod.get_int(TTL_POLICY_KEY)
    return {"action_digest": str(digest), "issued_at": _stamp(created),
            "expires_at": _stamp(created + timedelta(hours=hours)),
            "policy_event_id": "", "policy_digest": ""}


def expired(binding: Mapping[str, Any] | None, *,
            now: datetime | None = None) -> bool:
    """Whether a recorded binding's expiry has passed (a missing one has)."""
    if binding is None:
        return True
    deadline = parse_time(binding.get("expires_at"))
    return deadline is None or _now(now) > deadline


def revalidate(
    binding: Mapping[str, Any] | None, *, digest: str,
    now: datetime | None = None, graph: Any = None,
    answer_id: str | None = None,
    answered_at: object = None, check_policy: bool = True,
    check_governance: bool = False,
) -> Mapping[str, Any]:
    """Refuse unless the bound action may run right now; return the binding.

    ``answered_at`` is the stamp of the Answer when the check is for a card
    consumed later than it was answered: the answer had to land before the
    card expired, and the card is still refused after its deadline.
    """
    if binding is None:
        raise ApprovalBindingError(CODE_MISSING)
    if str(binding.get("action_digest") or "") != str(digest):
        raise ApprovalBindingError(CODE_DIGEST, {
            "bound": binding.get("action_digest"), "actual": digest})
    deadline = parse_time(binding.get("expires_at"))
    moment = _now(now)
    answered = parse_time(answered_at)
    if deadline is None or moment > deadline or (
            answered is not None and answered > deadline):
        raise ApprovalBindingError(CODE_EXPIRED, {
            "expires_at": binding.get("expires_at"), "now": _stamp(moment)})
    recorded = str(binding.get("policy_digest") or "") if check_policy else ""
    if recorded:
        current = policy_mod.version()
        if current["digest"] != recorded:
            raise ApprovalBindingError(CODE_POLICY, {
                "issued_under": binding.get("policy_event_id"),
                "current": current["event_id"]})
    governance = binding.get("governance") if check_governance else None
    if isinstance(governance, Mapping):
        from .governance_config import changed, snapshot
        moved = changed(dict(governance), snapshot())
        if moved:
            raise ApprovalBindingError(CODE_GOVERNANCE, {"changed": moved})
    if graph is not None and answer_id:
        from .access_broker import grant_revoked
        if grant_revoked(graph, answer_id):
            raise ApprovalBindingError(CODE_AUTHORITY, {"answer_id": answer_id})
    return binding


def require_launch(graph: Any, mission_id: str, payload: Mapping[str, Any],
                   *, find: Any) -> Any:
    """The approval Answer that authorizes launching this exact mission, revalidated now.

    The answer is consumed here: it must still bind this exact mission, be
    inside its window, rest on the policy it was issued under, and come
    from a principal whose grant was not revoked. ``find`` is
    ``MissionService._delivery_approval``: the newest canonical approval for
    the unchanged mission, or None when no answer binds the mission about
    to run.
    """
    from .mission import check_approval, mission_digest
    answer = find(mission_id, dict(payload))
    if answer is None:
        raise ApprovalBindingError(
            CODE_DIGEST, "no approval answer binds the mission about to run")
    digest = mission_digest(dict(payload))
    check_approval(dict(payload), approved_digest=str(answer.payload.get("digest")),
                   approved_base_commit=str(answer.payload.get("base_commit")))
    binding = binding_of(answer) or legacy_binding(answer, digest=digest)
    revalidate(binding, digest=digest, graph=graph, answer_id=answer.id, check_governance=True)
    return answer


def require_mission_decision(graph: Any, mission_id: str, payload: Mapping[str, Any],
                             decision_id: str | None, *, answerable: bool = True) -> Any:
    """Require the current asserted approval card for this exact Mission."""
    from .mission import mission_digest
    from .mission_contract import mission_contract
    card = graph.get(str(decision_id)) if decision_id else None
    if card is None:
        raise ApprovalBindingError("approve.decision_missing", mission_id)
    if (card.type != "Decision" or graph.head_of(card.id).id != card.id
            or "approve" not in (card.payload.get("options") or [])
            or card.payload.get("kind") not in (None, "mission_approval")):
        raise ApprovalBindingError("approve.decision_invalid")
    targets = [node.id for _, node in graph.neighbors(card.id, edge_type="decides", direction="out")]
    if targets != [mission_id]:
        raise ApprovalBindingError("approve.decision_target_mismatch")
    digest = mission_digest(dict(payload))
    if card.payload.get("mission_digest") != digest:
        raise ApprovalBindingError(CODE_DIGEST)
    if card.payload.get("base_commit") != mission_contract(dict(payload)).repository.base_commit:
        raise ApprovalBindingError("approval.base_commit_mismatch")
    if answerable:
        answers = graph.neighbors(card.id, edge_type="answers", direction="in")
        require_answerable(card, closed=bool(answers))
        binding = binding_of(card)
        if binding is not None:
            revalidate(binding, digest=digest)
    return card


def require_amendment(decision: Any, **observed: Any) -> None:
    """An envelope-amendment card acts only on the exact amendment it bound."""
    revalidate(binding_of(decision), digest=amendment_action_digest(
        {**decision.payload, **observed}))


def require_answerable(decision: Any, *, now: datetime | None = None,
                       closed: bool = False) -> None:
    """A card may be answered once, and a bound card only inside its window.

    ``closed`` is the site's own "already answered" verdict; it is refused
    first so a repeat answer never re-runs a transition that already
    happened, and a bound card is then refused by name when its window
    passed or its authorizing policy moved.
    """
    if closed:
        raise ServiceError("decision.already_answered", decision.id)
    binding = binding_of(decision)
    if binding is None:
        return
    revalidate(binding, digest=str(binding.get("action_digest") or ""), now=now)
