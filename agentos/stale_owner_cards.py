"""Withdraw Mission approval cards nobody can answer any more.

An 'Approve mission' card stays in Needs you until it has an Answer. When
its Mission has no mission record, or a newer version replaced the card or
its Mission, approving it can only fail, yet the card kept asking. The
server's 5-minute housekeeping step withdraws such a card with an
agentos-attributed Answer, so Needs you drops it.

Fails closed: a card whose Mission lookup raises, a card that already has
any Answer, and a card that does not decide exactly one Mission stay open.
No Mission node, mission record or other card kind is touched.

The same step withdraws owner-only Operator Brain cards nobody can act on
(``withdraw_dead_brain_cards``). Only the owner may answer those kinds, so
no agent could clear them: on 2026-11-04, 22 of the 25 cards in Needs you
were such cards, from August to November.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

_STALE_APPROVAL_KINDS = (None, "mission_approval")
#: Mission states after which a Brain card about that Mission changes nothing.
#: FAILED stays out: a retry card exists to act on a FAILED Build.
_SETTLED_MISSION_STATES = frozenset({"MERGED", "CANCELLED", "ALREADY_SATISFIED"})
#: A planning action only produces a spec that is approved before anything
#: runs. Its review card is how the owner reverses planning trust, so it stays
#: open this long, then leaves without a ratify or reverse.
_PLANNING_REVIEW_CLASSES = frozenset({"plan_queued", "planning_answer", "planning_retry"})
_PLANNING_REVIEW_WINDOW = timedelta(hours=1)


def withdraw_unanswerable(service) -> list[dict]:
    """Withdraw every unanswered approval card that can no longer be answered.

    Returns one record per withdrawn card: its decision id, the Mission it
    decided and the reason (mission_missing or authority_replaced).
    """
    graph = getattr(service, "graph", None)
    if graph is None:
        return []
    withdrawn = []
    for decision, mission in _stale_approval_candidates(graph):
        reason = _stale_approval_reason(service, decision, mission)
        if reason is None:
            continue
        if _stale_approval_withdraw(graph, decision, reason):
            withdrawn.append({"decision_id": decision.id,
                              "mission_id": mission.id, "reason": reason})
    return withdrawn + withdraw_dead_brain_cards(service)


def withdraw_dead_brain_cards(service, now: datetime | None = None) -> list[dict]:
    """Withdraw unanswered owner-only Brain cards that nobody can act on.

    A card is dead when an answer would be refused now (its window passed
    or its policy moved), when it predates approval bindings by more than a
    card's lifetime, when it reviews a planning action that approval
    reviews anyway and that has been open for an hour, or when it asks to act
    on a Build that has settled. The
    withdrawal records no ratify, reverse or grant, so no trust record moves.
    """
    graph = getattr(service, "graph", None)
    if graph is None:
        return []
    from .brain_trust import OWNER_ONLY_DECISION_KINDS
    try:
        rows = service.open_decisions()
    except Exception:
        # An unreadable Needs you withdraws nothing.
        return []
    withdrawn = []
    for row in rows:
        try:
            decision = graph.require(str(row["decision_id"]))
            if decision.payload.get("kind") not in OWNER_ONLY_DECISION_KINDS:
                continue
            reason = _dead_brain_card_reason(service, decision, now)
        except Exception:
            # An observation failure cannot withdraw an owner's card.
            continue
        if reason is not None and _stale_approval_withdraw(graph, decision, reason):
            withdrawn.append({"decision_id": decision.id,
                              "mission_id": _target_mission(decision.payload),
                              "reason": reason})
    return withdrawn


def _dead_brain_card_reason(service, decision, now: datetime | None = None) -> str | None:
    from . import approval_binding, brain_trust, policy as policy_mod
    payload = decision.payload
    current = now or datetime.now(timezone.utc)
    created = approval_binding.parse_time(decision.created_at)
    if approval_binding.binding_of(decision) is not None:
        try:
            approval_binding.require_answerable(decision, now=now)
        except approval_binding.ApprovalBindingError as exc:
            return exc.code
    else:
        lifetime = timedelta(hours=policy_mod.get_int(approval_binding.TTL_POLICY_KEY))
        if created is not None and current - created > lifetime:
            return "card_lifetime_passed"
    if (payload.get("kind") == brain_trust.RATIFICATION_KIND
            and payload.get("action_class") in _PLANNING_REVIEW_CLASSES
            and created is not None and current - created > _PLANNING_REVIEW_WINDOW):
        return "review_window_passed"
    mission_id = _target_mission(payload)
    if payload.get("kind") == brain_trust.AUTHORIZATION_KIND and mission_id:
        row = service._maybe_mission_row(mission_id)
        if row is not None and row.get("state") in _SETTLED_MISSION_STATES:
            return "mission_settled"
    return None


def _target_mission(payload) -> str | None:
    target = payload.get("target") if isinstance(payload.get("target"), dict) else {}
    value = payload.get("mission_id") or target.get("mission_id")
    return str(value) if value else None


def _stale_approval_candidates(graph) -> list:
    """(Decision, Mission) for each unanswered approval card on one Mission."""
    from .storage.node_reads import decision_candidates
    decisions = decision_candidates(graph)
    out = []
    for decision in decisions:
        payload = decision.payload
        options = payload.get("options")
        if (payload.get("kind") not in _STALE_APPROVAL_KINDS
                or not isinstance(options, list) or "approve" not in options):
            continue
        if graph.neighbors(decision.id, edge_type="answers", direction="in"):
            continue
        targets = [node for _, node in graph.neighbors(
            decision.id, edge_type="decides", direction="out")]
        if len(targets) != 1 or targets[0].type != "Mission":
            continue
        out.append((decision, targets[0]))
    return out


def _stale_approval_reason(service, decision, mission) -> str | None:
    """Why the card can no longer be answered, or None to keep it open."""
    graph = service.graph
    try:
        row = service._maybe_mission_row(mission.id)
        replaced = (graph.head_of(decision.id).id != decision.id
                    or graph.head_of(mission.id).id != mission.id)
    except Exception:
        # An observation failure cannot withdraw an owner's card.
        return None
    if replaced:
        return "authority_replaced"
    if row is None:
        return "mission_missing"
    return None


def _stale_approval_withdraw(graph, decision, reason: str) -> bool:
    """Record the agentos withdrawal unless the card was answered meanwhile."""
    with graph.transaction():
        if graph.neighbors(decision.id, edge_type="answers", direction="in"):
            return False
        answer = graph.put_node("Answer", {
            "choice": "withdrawn", "reason": reason, "approver": "agentos",
        }, {"creator": "agentos"})
        graph.put_edge(answer.id, decision.id, "answers")
    return True
