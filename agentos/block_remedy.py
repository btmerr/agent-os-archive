"""A review or overseer block arrives with a drafted remedy the owner can approve.

A block alone is clicked through: the monitor flagged the problem, the human
acknowledged it, and the problem survived. So every mission block that has a
corrective path gets a ``block_remedy`` card carrying one exact drafted
action: the corrective reply the planner's replan path would run if the
owner had typed it. The draft is model-free. It lists the blocking findings
and asks for a minimal-delta successor; ``MissionService.reply`` adds the
recorded corrective-replan context when it runs.

Choices:

- ``approve_remedy`` runs that reply once, as the approver. The approval
  binds the draft's digest; a changed draft or a mission that moved on
  refuses instead of running something else.
- ``reject`` records the choice. The mission stays as it was.
- ``escalate`` pages the owner device through the system-health pager with
  the draft attached, and offers the remedy again from that page.

A standing Brain ratification grant whose exact scope is the corrective
reply class for this repository may answer the card automatically, within
its own use limit; every automatic answer records a Receipt on the grant.
No grant is created or widened here. Nothing runs without an answer.

Every proposal, answer and effect is an Event on the mission's run.
"""
from __future__ import annotations

import logging
import re
import threading
import time

from . import incidents
from .errors import ServiceError
from .ids import content_digest, utc_now
from .mission_contract import mission_contract

KIND = "block_remedy"
OPTIONS = ["approve_remedy", "reject", "escalate"]
GRANT_APPROVER = "agentos-grant"
GRANT_USE_EFFECT = "block_remedy_grant_use"
BLOCK_STATES = frozenset({"FAILED", "RECOVERY_REQUIRED"})
BLOCK_MARKERS = ("overseer blocked:", "criterion_unverified")
EVENT_PROPOSED = "remedy.proposed"
EVENT_ANSWERED = "remedy.answered"
EVENT_APPLIED = "remedy.applied"
EVENT_ESCALATED = "remedy.escalated"
ESCALATION_PREFIX = "block_remedy_escalated"
REOFFER_ACTION = "block_remedy.reoffer"
_FINDING_LIMIT = 12
_FINDING_CHARS = 400


def _start_thread(target) -> None:
    threading.Thread(target=target, name="agentos-block-remedy", daemon=True).start()


def is_block(state: str | None, blocked: str | None) -> bool:
    text = str(blocked or "")
    return state in BLOCK_STATES and any(marker in text for marker in BLOCK_MARKERS)


def episode(row: dict) -> str:
    """One card per (run, state, blocked reason); a new block is a new card."""
    reason = content_digest(str(row.get("blocked_reason") or "")[:_FINDING_CHARS])[:16]
    return f"{row.get('run_id') or 'no-run'}:{row['state']}:{reason}"


def _criterion_finding(text: str, criteria: tuple[str, ...]) -> str:
    match = re.match(r"^criterion_unverified\.(\d+)", text)
    if match and 1 <= int(match[1]) <= len(criteria):
        text = f'{text}: "{criteria[int(match[1]) - 1]}"'
    return text[:_FINDING_CHARS]


def blocking_findings(graph, mission_id: str, row: dict) -> list[str]:
    """The binding review's blockers, drift and findings, else the blocked reason."""
    findings: list[str] = []
    mission = graph.get(mission_id)
    criteria = mission_contract(mission.payload).success_criteria if mission is not None else ()
    for _, run in graph.neighbors(mission_id, edge_type="executed_as", direction="out"):
        if run.type != "Run" or (row.get("run_id") and run.id != row["run_id"]):
            continue
        for _, review in graph.neighbors(run.id, edge_type="reviewed_by", direction="out"):
            if review.type != "Review" or review.payload.get("approve") is not False:
                continue
            from .bundles import is_binding_review
            if not is_binding_review(review.payload):
                continue
            for item in [*(review.payload.get("drift_reasons") or []), *(review.payload.get("blockers") or [])]:
                text = str(item).strip()
                if text and text not in findings:
                    findings.append(_criterion_finding(text, criteria))
            findings.extend(item[:_FINDING_CHARS] for item in review.payload.get("findings") or []
                            if isinstance(item, str) and item.strip())
    findings = list(dict.fromkeys(findings))
    if not findings:
        reason = str(row.get("blocked_reason") or "").strip()
        for marker in BLOCK_MARKERS:
            if reason.startswith(marker):
                reason = reason[len(marker):].strip()
        findings = [part.strip()[:_FINDING_CHARS] for part in reason.split(";") if part.strip()]
    return findings[:_FINDING_LIMIT]


def draft(graph, mission_id: str, row: dict) -> dict | None:
    """The corrective reply as the owner would type it; None without a conversation."""
    conversation_id = row.get("conversation_id")
    if not conversation_id:
        return None
    findings = blocking_findings(graph, mission_id, row)
    if not findings:
        return None
    numbered = "\n".join(f"{index}. {text}" for index, text in enumerate(findings, 1))
    message = (
        f"Corrective replan for mission {mission_id}, blocked at {row['state']} "
        "(remedy drafted by Agent OS from the recorded block).\n"
        "Plan a minimal-delta successor that fixes exactly these blocking findings "
        "and keeps every other part of the accepted spec unchanged:\n"
        f"{numbered}\n"
        "Start from the recorded candidate when one survives, restate each finding "
        "as a success criterion, and do not regenerate work the review already accepted.")
    summary = (f"Approving runs one corrective replan on conversation {conversation_id}: "
               f"a minimal-delta successor spec that fixes {len(findings)} blocking "
               f"finding{'s' if len(findings) != 1 else ''} ({findings[0][:120]}"
               f"{'; ...' if len(findings) > 1 else ''}). The successor still needs its own "
               "approval before anything executes. Rejecting leaves the mission blocked.")
    return {"action": "reply", "mission_id": mission_id, "conversation_id": str(conversation_id),
            "message": message, "findings": findings, "summary": summary}


def remedy_digest(remedy: dict) -> str:
    return content_digest({key: remedy.get(key) for key in ("action", "mission_id", "conversation_id", "message")})


def _event(service, row: dict, kind: str, detail: dict) -> None:
    run_id = row.get("run_id")
    if run_id:
        service._event(str(run_id), kind, detail)
        return
    node = service.graph.put_node("Event", {"kind": kind, "at": utc_now(), **detail}, {"creator": "agentos"})
    service.graph.put_edge(row["mission_id"], node.id, "produced")


def cards(graph, mission_id: str) -> list:
    return [node for _, node in graph.neighbors(mission_id, edge_type="decides", direction="in")
            if node.type == "Decision" and node.payload.get("kind") == KIND]


def _answered(graph, decision) -> bool:
    return bool(graph.neighbors(decision.id, edge_type="answers", direction="in"))


def open_card(graph, mission_id: str):
    for decision in cards(graph, mission_id):
        if not _answered(graph, decision):
            return decision
    return None


def withdraw(service, mission_id: str, *, corrective_reply: str):
    """Close an open remedy after a corrective reply was accepted elsewhere."""
    graph = service.graph
    with graph.transaction():
        decision = open_card(graph, mission_id)
        if decision is None:
            return None
        reason = f"Corrective reply {corrective_reply} accepted under the Goal grant."
        answer = graph.put_node("Answer", {"choice": "withdrawn", "approver": "operator-brain",
            "reason": reason}, {"creator": "operator-brain"})
        graph.put_edge(answer.id, decision.id, "answers")
        event = graph.put_node("Event", {"kind": EVENT_ANSWERED, "at": utc_now(),
            "decision_id": decision.id, "choice": "withdrawn", "approver": "operator-brain",
            "reason": reason}, {"creator": "operator-brain"})
        graph.put_edge(decision.payload.get("run_id") or mission_id, event.id, "produced")
        return answer


def review_infrastructure_only(graph, row: dict) -> bool:
    """Every rejecting binding review on the run failed on review
    infrastructure (overseer.infrastructure_shaped_review): the recovery path
    resumes the same candidate, so no corrective re-plan is drafted
    (2026-10-30: such cards proposed re-plans for a stale transport pin)."""
    from .bundles import is_binding_review
    from .overseer import infrastructure_shaped_review
    if not row.get("run_id"):
        return False
    rejected = [node for _, node in graph.neighbors(row["run_id"], edge_type="reviewed_by", direction="out")
                if node.type == "Review" and is_binding_review(node.payload)
                and node.payload.get("approve") is not True]
    return bool(rejected) and all(infrastructure_shaped_review(node.payload) for node in rejected)


def offer(service, mission_id: str, *, row: dict | None = None, auto_approve: bool = True):
    """The remedy card for the mission's current block, drafted once per episode."""
    row = row if row is not None else service._mission_row(mission_id)
    if not is_block(row.get("state"), row.get("blocked_reason")):
        return None
    graph = service.graph
    if review_infrastructure_only(graph, row):
        return None
    key = episode(row)
    existing = None
    for decision in cards(graph, mission_id):
        if _answered(graph, decision):
            continue
        if decision.payload.get("episode") == key and existing is None:
            existing = decision
            continue
        answer = graph.put_node("Answer", {"choice": "withdrawn", "approver": "agentos",
                                           "reason": "superseded: the block moved on"}, {"creator": "agentos"})
        graph.put_edge(answer.id, decision.id, "answers")
    if existing is not None:
        return existing
    remedy = draft(graph, mission_id, row)
    if remedy is None:
        return None
    mission = graph.get(mission_id)
    payload = mission.payload if mission is not None else {}
    goal = str(payload["goal"] if "goal" in payload else "").strip() or mission_id
    digest = remedy_digest(remedy)
    proposed = graph.put_node("Event", {"kind": EVENT_PROPOSED, "at": utc_now(), "mission_id": mission_id,
        "run_id": row.get("run_id"), "episode": key, "remedy": remedy, "remedy_digest": digest},
        {"creator": "agentos"})
    graph.put_edge(str(row["run_id"]) if row.get("run_id") else mission_id, proposed.id, "produced")
    decision = graph.put_node("Decision", {
        "kind": KIND, "mission_id": mission_id, "run_id": row.get("run_id"), "episode": key,
        "state": row["state"], "blocked_reason": str(row.get("blocked_reason") or "")[:_FINDING_CHARS],
        "title": f"Blocked with a remedy: {goal[:60]}",
        "question": "Approve the drafted corrective replan, reject it, or escalate to a person?",
        "why_now": remedy["summary"],
        "options": list(OPTIONS),
        "default": "nothing runs until you answer; reject keeps the mission blocked as it is",
        "consequence_if_ignored": "the mission stays blocked and no successor is planned",
        "draft_id": proposed.id, "remedy": remedy, "remedy_digest": digest,
        "findings": remedy["findings"],
    }, {"creator": "agentos", "mission": mission_id})
    graph.put_edge(decision.id, mission_id, "decides")
    grant = grant_covering(service, mission, remedy) if auto_approve else None
    if grant is not None:
        _auto_approve(service, decision, mission_id, grant)
        return decision
    notify = getattr(service, "notifier", None)
    if notify is not None:
        notify.notify(decision)
    return decision


def offer_on_transition(service, mission_id: str, state: str, blocked: str | None):
    """The transition hook: never lets a remedy failure break the transition."""
    if not is_block(state, blocked):
        return None
    try:
        return offer(service, mission_id)
    except Exception:  # the transition is the fact; the remedy is advice
        import logging
        logging.getLogger(__name__).exception("block remedy was not offered for %s", mission_id)
        return None


def notification_line(service, mission_id: str) -> str:
    card = open_card(service.graph, mission_id)
    if card is None:
        return ""
    return f"\nRemedy drafted ({card.payload.get('draft_id')}): {card.payload.get('why_now')}"


def grant_covering(service, mission, remedy: dict):
    """An active owner ratification grant whose exact scope is the corrective
    reply class for this mission's repository, with uses left; else None."""
    if mission is None:
        return None
    repository = mission.payload["repository"] if "repository" in mission.payload else None
    root = str((repository or {}).get("root") or "") if isinstance(repository, dict) else ""
    if not root:
        return None
    from .brain_trust import CLASS_CORRECTIVE_REPLY, _active_ratification_grants, grant_active
    graph = service.graph
    for grant in _active_ratification_grants(graph):
        scope = grant.payload.get("scope") or {}
        if scope.get("action_class") != CLASS_CORRECTIVE_REPLY or str(scope.get("repo_root") or "") != root:
            continue
        if not grant_active(graph, grant):
            continue
        used = sum(1 for _, node in graph.neighbors(grant.id, edge_type="receipt_of", direction="in")
                   if node.type == "Receipt" and node.payload.get("effect") == GRANT_USE_EFFECT)
        limit = grant.payload.get("use_limit")
        if type(limit) is int and used < limit:
            return grant
    return None


def _auto_approve(service, decision, mission_id: str, grant) -> None:
    receipt = service.graph.put_node("Receipt", {"effect": GRANT_USE_EFFECT, "grant": grant.id,
        "decision": decision.id, "mission": mission_id, "at": utc_now()}, {"creator": "agentos"})
    service.graph.put_edge(receipt.id, grant.id, "receipt_of")
    answer(service, decision=decision, mission_id=mission_id, choice="approve_remedy",
           approver=GRANT_APPROVER, grant_id=grant.id, start=_start_thread)


def answer(service, *, decision, mission_id: str | None, choice: str, approver: str,
           grant_id: str | None = None, start=None) -> dict:
    """Record the choice, then take exactly the drafted action for approve."""
    if not mission_id:
        raise ServiceError("block_remedy.mission_missing")
    if choice not in OPTIONS:
        raise ServiceError("decision.choice_invalid", {"choice": choice, "options": OPTIONS})
    graph = service.graph
    row = service._mission_row(mission_id)
    remedy = decision.payload.get("remedy") or {}
    digest = str(decision.payload.get("remedy_digest") or "")
    if choice == "approve_remedy":
        if row["state"] not in BLOCK_STATES or episode(row) != decision.payload.get("episode"):
            raise ServiceError("block_remedy.episode_changed", {"state": row["state"]})
        if not remedy or remedy_digest(remedy) != digest or remedy.get("mission_id") != mission_id:
            raise ServiceError("block_remedy.digest_mismatch", decision.id)
    node = graph.put_node("Answer", {"choice": choice, "approver": approver, "remedy_digest": digest,
                                     **({"grant_id": grant_id} if grant_id else {})},
                          {"creator": approver})
    graph.put_edge(node.id, decision.id, "answers")
    _event(service, row, EVENT_ANSWERED, {"decision_id": decision.id, "choice": choice, "approver": approver,
                                          "remedy_digest": digest, **({"grant_id": grant_id} if grant_id else {})})
    if choice == "reject":
        return service.show(mission_id)
    if choice == "escalate":
        return _escalate(service, decision, row, approver)
    return _apply(service, decision, row, remedy, approver, start=start)


#: SQLSTATEs a retry can clear: statement timeout, serialization failure,
#: deadlock, lock not available.
_TRANSIENT_SQLSTATES = frozenset({"57014", "40001", "40P01", "55P03"})
RETRY_DELAYS = (5.0, 20.0)
_sleep = time.sleep


def _transient(error: BaseException) -> bool:
    return str(getattr(error, "sqlstate", "") or "") in _TRANSIENT_SQLSTATES


def _reply_retrying(service, remedy: dict, approver: str):
    """Send the corrective reply, retrying a transient database failure."""
    for delay in (*RETRY_DELAYS, None):
        try:
            return service.reply(conversation_id=remedy["conversation_id"], message=remedy["message"],
                                 actor=approver)
        except Exception as error:
            if delay is None or not _transient(error):
                raise
            _sleep(delay)


def _apply(service, decision, row: dict, remedy: dict, approver: str, *, start=None) -> dict:
    mission_id = str(row["mission_id"])

    def run():
        try:
            view = _reply_retrying(service, remedy, approver)
            _event(service, row, EVENT_APPLIED, {"decision_id": decision.id, "approver": approver,
                "remedy_digest": decision.payload.get("remedy_digest"), "outcome": "replanned",
                "result_state": view.get("state") if isinstance(view, dict) else None,
                "conversation_id": view.get("conversation_id") if isinstance(view, dict) else None})
            return view
        except Exception as error:
            # Spool first and without the database: the event write below can
            # fail on the same timeout. record() skips a None root, never raises.
            incidents.record(getattr(service, "state_root", None), component="remedy_apply",
                             cause=type(error).__name__, detail=error, mission_id=mission_id)
            _event(service, row, EVENT_APPLIED, {"decision_id": decision.id, "approver": approver,
                "remedy_digest": decision.payload.get("remedy_digest"), "outcome": "failed",
                "error": f"{type(error).__name__}: {error}"[:300]})
            # The answered card is spent; without a fresh one the mission sat
            # blocked with no next step (2026-11-14: a statement timeout lost
            # the approved replan of mission 01M7D88RGW for two hours). The
            # fresh card never auto-approves, so a failing remedy cannot loop.
            try:
                offer(service, mission_id, auto_approve=False)
            except Exception:
                logging.getLogger(__name__).exception("block remedy was not re-offered for %s", mission_id)
            raise

    if start is not None:
        start(run)
        return {"decision_id": decision.id, "choice": "approve_remedy", "mission_id": mission_id,
                "remedy": "started"}
    return run()


def _escalate(service, decision, row: dict, approver: str) -> dict:
    from .system_health import page_condition
    mission_id = str(row["mission_id"])
    remedy = decision.payload.get("remedy") or {}
    paged = page_condition(
        service, f"{ESCALATION_PREFIX}.{mission_id[:16]}", source=KIND,
        title=f"Escalated block: {str(decision.payload.get('title') or mission_id)[:90]}",
        message=(f"{approver} escalated mission {mission_id} ({row['state']}). Drafted remedy "
                 f"{decision.payload.get('draft_id')}: {remedy.get('summary', '')}"),
        recovery_action={"name": REOFFER_ACTION, "args": {"mission_id": mission_id},
                         "summary": "Offer the drafted remedy again as a fresh approval card on the mission."})
    _event(service, row, EVENT_ESCALATED, {"decision_id": decision.id, "approver": approver,
                                           "page": paged.get("decision"), "condition": paged.get("condition")})
    return {"decision_id": decision.id, "choice": "escalate", "mission_id": mission_id, "paged": paged}


def reoffer_action(service, args: dict) -> dict:
    """The system-health recovery action behind an escalated block."""
    mission_id = str((args or {}).get("mission_id") or "")
    if not mission_id:
        raise ValueError("mission_id is required")
    decision = offer(service, mission_id)
    return {"mission_id": mission_id, "decision": decision.id if decision is not None else None,
            "status": "offered" if decision is not None else "no_block"}
