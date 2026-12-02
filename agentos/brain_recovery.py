"""Operator-proven recovery diagnosis tree for Operator Brain.

Turns bounded, structured facts about one stuck mission (mission detail,
recovery hints, linked Run/Evidence/Review/Receipt/Event artifacts, and
safely bounded run-directory evidence) into at most one stable, evidence-
backed recovery diagnosis. This module never mutates anything and never
executes a verification command, a git operation, or a service call other
than the read-only projections MissionService already exposes
(``show``, ``recovery_hint``) plus the shared ``bundles``/
``verification_preflight`` read-side helpers. It never decides retry
eligibility itself -- that remains MissionService's single policy authority
(``recovery_eligibility`` in ``agentos/service.py``). Semantic failures are
observations for the Brain to investigate and choose how to address. Only
bounded mechanical retries may dispatch before a model turn, through the
existing action authorization checks.

Precedence (checked in this exact order, first match wins):
  1. invalid_verification_receipt  -> retry_pipeline
  2. infrastructure_death          -> retry_run
  3. review_infrastructure         -> retry_pipeline
  4. overseer_rejection            -> revised_reply observation (light/heavy)
  5. hazardous_verification_lane   -> revised_spec observation
  6. exact_main_recomposition_failure (RECOMPOSE_BLOCKED only) -> retry_pipeline advice
  otherwise                        -> escalation (report-only, non-mutating)

A durable one-attempt budget is enforced per (mission_id, disposition): once
an authorized attempt of that disposition has actually executed for this
mission, the same disposition is never proposed again for that mission --
unchanged or freshly-failing evidence downgrades to a budget-exhausted
escalation instead of a repeat proposal.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from .blocker_severity import classify_blocker_severity
from .bundles import collect_mission_bundle, is_binding_review
from .ids import content_digest
from .overseer import infrastructure_shaped_review
from .verification_preflight import preflight_verification

DIAGNOSIS_EVENT_KIND = "operator_brain.recovery_diagnosis"

STUCK_STATES = frozenset({"APPROVED", "FAILED", "RECOVERY_REQUIRED", "RECOMPOSE_BLOCKED"})

DISPOSITIONS = frozenset({
    "retry_pipeline", "retry_run", "revised_reply", "revised_spec",
    "escalation",
})

_HAZARD_CODES = frozenset({
    "supervisor_spawning_module", "candidate_mutating_module",
})
_REVIEW_INFRA_BLOCKERS = frozenset({
    "overseer.review_failed:all_reviewers_failed", "overseer.review_transport_unavailable",
    "overseer.review_scorer_unavailable",
})

#: Bounded read from a run directory: enough to see a supervisor outcome's
#: status/reasons, never a full stdout/stderr transcript.
_RUN_FILE_MAX_BYTES = 8192


@dataclass(frozen=True)
class RecoveryDiagnosis:
    """One stable, evidence-backed recovery diagnosis for one mission."""

    mission_id: str
    failure_class: str
    disposition: str
    summary: str
    evidence: dict[str, Any]
    blockers: tuple[str, ...] = ()
    remediation_weight: str | None = None
    proposed_action: dict[str, Any] | None = None
    budget_limit: int = 1


def diagnosis_payload(diagnosis: RecoveryDiagnosis) -> dict:
    """The stable, JSON-serializable shape recorded and shown to the operator."""
    return {
        "kind": DIAGNOSIS_EVENT_KIND,
        "mission_id": diagnosis.mission_id,
        "failure_class": diagnosis.failure_class,
        "disposition": diagnosis.disposition,
        "summary": diagnosis.summary,
        "evidence": diagnosis.evidence,
        "blockers": list(diagnosis.blockers),
        "remediation_weight": diagnosis.remediation_weight,
        "proposed_action": diagnosis.proposed_action,
        "budget_limit": diagnosis.budget_limit,
    }


def evidence_digest(diagnosis: RecoveryDiagnosis) -> str:
    payload = diagnosis_payload(diagnosis)
    del payload["kind"]
    return content_digest(payload)


# -- safe, bounded run-directory reads -------------------------------------

def _safe_read_run_file(
    run_dir: str, filename: str, *, state_root: Path,
    max_bytes: int = _RUN_FILE_MAX_BYTES,
) -> str | None:
    """Best-effort bounded read of one file inside a Run's run_dir.

    Fails closed to None on anything ambiguous: a relative or symlinked
    run_dir, a run_dir that resolves outside the configured state root, a
    missing/symlinked/non-regular target file, or any OS-level error. Never
    raises -- a diagnosis must survive stale, escaped, or adversarial
    on-disk evidence.
    """
    try:
        root = Path(state_root).resolve(strict=True)
    except OSError:
        return None
    run_path = Path(str(run_dir))
    if not run_path.is_absolute() or run_path.is_symlink():
        return None
    try:
        resolved_dir = run_path.resolve(strict=True)
        resolved_dir.relative_to(root)
    except (OSError, ValueError):
        return None
    target = run_path / filename
    if target.is_symlink() or not target.is_file():
        return None
    try:
        resolved_target = target.resolve(strict=True)
        resolved_target.relative_to(root)
    except (OSError, ValueError):
        return None
    try:
        with open(target, "rb") as handle:
            data = handle.read(max_bytes)
    except OSError:
        return None
    return data.decode("utf-8", errors="replace")


def read_run_outcome(run_node, *, state_root: Path) -> dict | None:
    """Defensively read the supervisor's durable outcome record, if any.

    Tolerates a missing or malformed file; never treats this as stronger
    evidence than the structured graph facts (recovery_hint, blocked_reason,
    Review/Receipt payloads) -- it only enriches the evidence shown, never
    substitutes for the eligibility MissionService already computed.
    """
    import json

    run_dir = (run_node.payload or {}).get("run_dir") if run_node else None
    if not isinstance(run_dir, str) or not run_dir:
        return None
    text = _safe_read_run_file(run_dir, "outcome", state_root=state_root)
    if text is None:
        return None
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


# -- append-only diagnosis recording / one-attempt budget -------------------

def record_diagnosis_event(graph, actor: str, diagnosis: RecoveryDiagnosis):
    """Append one Event for this diagnosis, reusing any existing Event whose
    evidence digest is unchanged -- never a duplicate for the same facts,
    regardless of what else has been recorded for this mission since."""
    digest = evidence_digest(diagnosis)
    matches = graph.events_with_kind_prefix(
        kind_prefix=DIAGNOSIS_EVENT_KIND,
        payload_equals={
            "mission_id": diagnosis.mission_id,
            "digest": digest,
        },
        creator=actor,
        limit=1,
    )
    if matches:
        return matches[0]
    payload = {**diagnosis_payload(diagnosis), "digest": digest}
    node = graph.put_node("Event", payload, {"creator": actor})
    graph.put_edge(node.id, diagnosis.mission_id, "derived_from")
    return node


def attempts_consumed(graph, mission_id: str, disposition: str) -> int:
    """Count durably-executed recovery attempts of one disposition for one
    mission -- an authorized proposal that only reached "awaiting_human" (not
    yet answered, or rejected) never counts; an executed goal-delegated
    retry counts exactly like an executed authorized one.

    The native storage query counts authorized and goal-delegated effects
    in one snapshot, applying every predicate before counting so unrelated
    graph traffic cannot hide an old attempt."""
    from .storage.brain_reads import recovery_attempt_count
    return recovery_attempt_count(graph, mission_id, disposition)


def _owner_declined(graph, mission_id: str, disposition: str) -> bool:
    """A rejected recovery stays declined even when the world digest moves."""
    for decision in graph.iter_type(
        "Decision", payload={
            "kind": "operator_brain.authorization",
            "recovery_mission_id": mission_id,
            "recovery_disposition": disposition,
        }, provenance={"creator": "operator-brain"},
    ):
        answer = max(
            (node for _, node in graph.neighbors(
                decision.id, edge_type="answers", direction="in")
             if node.type == "Answer"),
            key=lambda node: node.id, default=None)
        if answer is not None and answer.payload.get("choice") == "reject":
            return True
    return False


def _apply_budget(graph, diagnosis: RecoveryDiagnosis) -> RecoveryDiagnosis:
    if diagnosis.disposition == "escalation":
        return diagnosis
    if _owner_declined(graph, diagnosis.mission_id, diagnosis.disposition):
        return replace(
            diagnosis, disposition="escalation", proposed_action=None,
            summary=(f"{diagnosis.summary} The owner declined "
                     f"{diagnosis.disposition} on this mission; "
                     "this needs your direct attention."),
            evidence={**diagnosis.evidence, "owner_declined": True},
        )
    consumed = attempts_consumed(graph, diagnosis.mission_id, diagnosis.disposition)
    if consumed < diagnosis.budget_limit:
        return diagnosis
    return replace(
        diagnosis, disposition="escalation", proposed_action=None,
        summary=(
            f"{diagnosis.summary} The one-attempt recovery budget for "
            f"{diagnosis.disposition} on this mission is exhausted; this "
            "needs your direct attention rather than another automatic "
            "attempt."),
        evidence={**diagnosis.evidence, "budget_exhausted": True,
                  "prior_attempts": consumed},
    )


def automatic_proposal(diagnosis: dict) -> dict | None:
    """Only proven mechanical retries may preempt a model investigation.

    Semantic failures, including a red recomposition, remain observations.
    The normal action path still checks authority when the model chooses.
    """
    permitted = {
        "invalid_verification_receipt": "retry_pipeline",
        "verification_environment": "retry_pipeline",
        "infrastructure_death": "retry_run",
        "dependency_setup": "retry_run",
        "review_infrastructure": "retry_pipeline",
    }
    action = permitted.get(diagnosis.get("failure_class"))
    proposed = diagnosis.get("proposed_action")
    if (action and diagnosis.get("disposition") == action
            and isinstance(proposed, dict) and proposed.get("action") == action):
        return proposed
    return None


def launch_approval_hint(service, mission_id: str, row: dict, *, retry: bool = False) -> dict | None:
    """Read the exact launch refusal; replacement never inherits its authority.

    ``retry`` asks the same question for a failed Build whose next step would
    be retry_run, which launches under the old approval. Found 2026-11-11: two
    Builds lost their runs, their approvals passed the answer window, and the
    hint recommended a retry_run that answered approval.expired every time.
    """
    if row["state"] != "APPROVED" and not retry:
        return None
    from . import approval_binding
    from .access_broker import grant_revoked
    payload = dict(service.graph.require(mission_id).payload)
    try:
        approval_binding.require_launch(service.graph, mission_id, payload, find=service._delivery_approval)
    except approval_binding.ApprovalBindingError as exc:
        code = exc.code
        renewable = code in {approval_binding.CODE_POLICY, approval_binding.CODE_EXPIRED,
                             approval_binding.CODE_GOVERNANCE}
        if renewable:
            answer = service._delivery_approval(mission_id, payload)
            if answer is not None and grant_revoked(service.graph, answer.id):
                code, renewable = approval_binding.CODE_AUTHORITY, False
        return {"recommended_action": None, "recovery_code": code,
                "reason": (f"{code}: this approval cannot launch. " + (
                    "Reconcile any recorded Run first. If the requested work is still needed, "
                    "submit the unchanged complete spec and obtain a fresh exact digest/base "
                    "approval through the normal flow, then cancel the stale source. "
                    "Do not replay completed work or refresh the old approval."
                    if renewable else
                    "Reconcile the changed contract or revoked authority before proposing "
                    "replacement work; this refusal cannot renew authority."))}
    return None


def _lapsed_approval(service, mission_id: str, row: dict) -> dict | None:
    """The launch refusal for an approval that existed and no longer holds.

    A Build with no bound approval at all is left to the retry itself, and so
    is one whose approval cannot be read: the hint is advice, and the retry
    makes the same check before it launches anything.
    """
    from . import approval_binding
    try:
        hint = launch_approval_hint(service, mission_id, row, retry=True)
    except Exception:
        return None
    lapsed = {approval_binding.CODE_EXPIRED, approval_binding.CODE_POLICY,
              approval_binding.CODE_GOVERNANCE, approval_binding.CODE_AUTHORITY}
    return hint if hint and hint["recovery_code"] in lapsed else None


def lapsed_retry_hint(service, mission_id: str, row: dict, hint: dict) -> dict:
    """The launch refusal when ``hint`` recommends a retry_run that cannot launch, else ``hint``."""
    if hint.get("recommended_action") != "retry_run":
        return hint
    return _lapsed_approval(service, mission_id, row) or hint


def lapsed_retry_refusal(service, mission_id: str, row: dict, action: str) -> dict | None:
    """Why an otherwise eligible retry_run cannot launch under its old approval, or None."""
    lapsed = _lapsed_approval(service, mission_id, row) if action == "retry_run" else None
    return lapsed and {"mission_id": mission_id, "state": row["state"],
                       "requested_action": action, "recovery_hint": lapsed}


def _review_evidence(review, run_bundle, conversation_id: str | None) -> dict:
    """Keep corrective details and exact provenance, with a full-read pointer."""
    payload = review.payload
    analysis = str(payload.get("analysis") or "")
    findings = [str(item) for item in (payload.get("findings") or [])]
    excerpts = [item[:1000] for item in findings[:24]]
    return {
        "review_id": review.id, "review_digest": review.digest,
        "run_id": run_bundle.run.id, "conversation_id": conversation_id,
        **{key: payload.get(key) for key in (
            "head_commit", "base_commit", "effective_mission_digest",
            "manifest_digest", "reviewer_engine", "notes")},
        "analysis": analysis[:16000], "analysis_truncated": len(analysis) > 16000,
        "findings": excerpts, "findings_truncated": excerpts != findings,
        "review_evidence_sense": {"sense": "node_detail", "args": {"node_id": review.id}},
    }


# -- one diagnosis branch per failure class ----------------------------------

def _escalation(
    mission_id: str, failure_class: str, summary: str, *, evidence: dict,
    blockers: tuple[str, ...] = (), remediation_weight: str | None = None,
) -> RecoveryDiagnosis:
    return RecoveryDiagnosis(
        mission_id=mission_id, failure_class=failure_class,
        disposition="escalation", summary=summary, evidence=evidence,
        blockers=blockers, remediation_weight=remediation_weight,
        proposed_action=None)


#: Verification that could not run for its environment (the check cell, its
#: sandbox, a tool or resources): the hint resumes the retained candidate in
#: place, like an invalid receipt (2026-10-30: these escalated as "unknown").
VERIFICATION_ENVIRONMENT = ("verification.check_cell_unavailable", "containment_unavailable",
                            "environment_missing_tool", "environment_resource")


def _diagnose_invalid_receipt(
    mission_id: str, detail: dict, recovery_hint: dict,
) -> RecoveryDiagnosis | None:
    blocked_reason = str(detail.get("blocked_reason") or "")
    receipt = "receipt_invalid" in blocked_reason.casefold()
    if not receipt and not blocked_reason.startswith(VERIFICATION_ENVIRONMENT):
        return None
    if recovery_hint.get("recommended_action") != "retry_pipeline":
        return None
    review = detail.get("review") or {}
    evidence_summary = detail.get("evidence") or {}
    evidence = {
        "blocked_reason": blocked_reason,
        "run_id": detail.get("run_id"),
        "reviewed_head_commit": review.get("head_commit"),
        "candidate_head_commit": evidence_summary.get("head_commit"),
        "review_approved": review.get("approve"),
        "recovery_hint_reason": recovery_hint.get("reason"),
    }
    proposed = {
        "action": "retry_pipeline",
        "target": {"mission_id": mission_id},
        "rationale": (
            ("The durable verification receipt is invalid, but the "
             "successful, reviewed candidate remains retained and clean at "
             "the reviewed head; ") if receipt else
            ("Verification could not run for its environment, not for the "
             "candidate, which remains retained; ")) + (
            "resuming the pipeline re-verifies and "
            "re-reviews it in place rather than re-running the mission."),
    }
    return RecoveryDiagnosis(
        mission_id=mission_id,
        failure_class="invalid_verification_receipt" if receipt else "verification_environment",
        disposition="retry_pipeline",
        summary=("Invalid verification receipt on an otherwise successful, "
                  "retained, clean candidate.") if receipt else
                "Verification environment failure on a retained candidate.",
        evidence=evidence, proposed_action=proposed)


def _diagnose_infrastructure_death(
    mission_id: str, detail: dict, recovery_hint: dict, run_bundle,
    state_root: Path | None,
) -> RecoveryDiagnosis | None:
    if recovery_hint.get("recommended_action") != "retry_run":
        return None
    outcome = None
    if run_bundle is not None and state_root is not None:
        outcome = read_run_outcome(run_bundle.run, state_root=state_root)
    evidence = {
        "blocked_reason": detail.get("blocked_reason"),
        "run_id": detail.get("run_id"),
        "recovery_hint_reason": recovery_hint.get("reason"),
        "run_outcome": outcome,
    }
    dependency = str(recovery_hint.get('reason', '')).startswith('Dependency runtime changed:')
    dead_check = str(detail.get("blocked_reason") or "").startswith("verification.check_cell_unavailable")
    proposed = {
        "action": "retry_run",
        "target": {"mission_id": mission_id},
        "rationale": recovery_hint['reason'] if dependency or dead_check else (
            "The recorded run outcome is provider/transport "
            "infrastructure-shaped and produced no resumable candidate; "
            "retrying the run does not consume the automatic-fix budget."),
    }
    return RecoveryDiagnosis(
        mission_id=mission_id, failure_class=("dependency_setup" if dependency else
                                              "dead_check_operation" if dead_check else "infrastructure_death"),
        disposition="retry_run",
        summary=("Managed dependency setup is now available." if dependency else
                 "The check cell refused a finished command; a fresh run verifies again." if dead_check
                 else "Structured provider or transport infrastructure death."),
        evidence=evidence, proposed_action=proposed)


def _diagnose_review_infrastructure(
    mission_id: str, run_bundle, conversation_id: str | None, recovery_hint: dict,
) -> RecoveryDiagnosis | None:
    """Resume only when both the recorded reviews and service policy agree."""
    if run_bundle is None or recovery_hint.get("recommended_action") != "retry_pipeline":
        return None
    rejected = [review for review in run_bundle.reviews
                if is_binding_review(review.payload) and review.payload.get("approve") is not True]
    if not rejected or not all(infrastructure_shaped_review(review.payload) for review in rejected):
        return None
    for review in rejected:
        payload = review.payload
        blockers = payload.get("blockers") or []
        if (payload.get("approve") is not False or not blockers
                or payload.get("findings") or payload.get("drift_reasons")
                or any(str(code) not in _REVIEW_INFRA_BLOCKERS and not str(code).startswith("scorer.")
                       for code in blockers)):
            return None
    review = rejected[-1]
    return RecoveryDiagnosis(
        mission_id=mission_id, failure_class="review_infrastructure",
        disposition="retry_pipeline",
        summary="Review infrastructure failed on an eligible retained candidate.",
        evidence={**_review_evidence(review, run_bundle, conversation_id),
                  "blockers": list(review.payload.get("blockers") or []),
                  "review_outcome": review.payload.get("outcome"),
                  "recovery_hint_reason": recovery_hint.get("reason")},
        proposed_action={"action": "retry_pipeline", "target": {"mission_id": mission_id},
                         "rationale": ("The recorded review failed because review infrastructure was "
                                       "unavailable, and the service confirms the retained candidate can "
                                       "resume. Re-run verification and obtain a new binding review.")})


def _diagnose_overseer_rejection(
    mission_id: str, run_bundle, conversation_id: str | None,
) -> RecoveryDiagnosis | None:
    if run_bundle is None:
        return None
    review = next(
        (node for node in reversed(run_bundle.reviews)
         if is_binding_review(node.payload)), None)
    if review is None or review.payload.get("approve") is not False:
        return None
    blockers = [str(item) for item in (review.payload.get("blockers") or [])]
    drift_reasons = [str(item) for item in (review.payload.get("drift_reasons") or [])]
    severity = classify_blocker_severity(
        blockers=blockers, drift_reasons=drift_reasons)
    weight = "light" if severity == "light" else "heavy"
    evidence = {**_review_evidence(review, run_bundle, conversation_id),
                "blockers": blockers, "drift_reasons": drift_reasons}
    if not conversation_id:
        return _escalation(
            mission_id, "overseer_rejection",
            "The overseer rejected the candidate but this mission has no "
            "planning conversation to carry a revised reply; a superseding "
            "Mission must be created directly.",
            evidence=evidence, blockers=tuple(blockers),
            remediation_weight=weight)
    return RecoveryDiagnosis(
        mission_id=mission_id, failure_class="overseer_rejection",
        disposition="revised_reply",
        summary=(f"Binding overseer rejection ({weight} remediation). "
                 "Investigate the review findings and choose the next action."),
        evidence=evidence, blockers=tuple(blockers),
        remediation_weight=weight)


def _diagnose_hazardous_lane(
    mission_id: str, mission_payload: dict, repo_root: str | None,
    conversation_id: str | None,
) -> RecoveryDiagnosis | None:
    commands = mission_payload.get("verification_commands") or []
    if not commands or not repo_root:
        return None
    findings = [
        finding for finding in preflight_verification(
            commands, repo_root=repo_root)
        if finding.get("severity") == "blocking"
        and finding.get("code") in _HAZARD_CODES
    ]
    if not findings:
        return None
    finding = findings[0]
    evidence = {"finding": finding, "conversation_id": conversation_id}
    if not conversation_id:
        return _escalation(
            mission_id, "hazardous_verification_lane",
            "Verification names a containment-hazardous lane but this "
            "mission has no planning conversation to carry a revised spec; "
            "a superseding Mission must be created directly.",
            evidence=evidence)
    return RecoveryDiagnosis(
        mission_id=mission_id, failure_class="hazardous_verification_lane",
        disposition="revised_spec",
        summary=("Verification names a containment-hazardous, non-hermetic lane. "
                 "Investigate a supported proof path that preserves the accepted criteria."),
        evidence=evidence)


def _diagnose_recompose_blocked(
    mission_id: str, blocked_reason: str, bundle, recovery_hint: dict,
) -> RecoveryDiagnosis:
    receipts = [
        node for node in bundle.receipts
        if node.payload.get("effect") == "prospective_merge_gate"
    ]
    receipt = max(
        receipts, key=lambda node: node.payload.get("attempt", 0),
        default=None)
    evidence = {"blocked_reason": blocked_reason}
    if receipt is not None:
        evidence.update({
            "receipt_id": receipt.id,
            "command": receipt.payload.get("verification_command"),
            "exit_code": receipt.payload.get("verification_exit_code"),
            "base": receipt.payload.get("base"),
            "disposition": receipt.payload.get("disposition"),
        })
    evidence["recovery_hint_reason"] = recovery_hint.get("reason")
    if recovery_hint.get("recommended_action") != "retry_pipeline":
        return _escalation(
            mission_id, "exact_main_recomposition_failure",
            "Exact-main recomposition failed, but the retained candidate is "
            "not currently eligible for retry_pipeline; it needs direct "
            "owner attention.", evidence=evidence)
    proposed = {
        "action": "retry_pipeline",
        "target": {"mission_id": mission_id},
        "rationale": (
            "Guarded-lane recompose-and-reverify against the current "
            "origin/main stayed red through the one allowed retry; "
            "retrying resumes the merge attempt against the current base."),
    }
    return RecoveryDiagnosis(
        mission_id=mission_id,
        failure_class="exact_main_recomposition_failure",
        disposition="retry_pipeline",
        summary="Exact-main recomposition (recompose-and-reverify) failed.",
        evidence=evidence, proposed_action=proposed)


def _origin_idea_replaced(graph, mission_id: str) -> bool:
    """Retirement or an exact new queued submission ends family recovery."""
    from .brain_delegation import (
        _idea_family_ids, _idea_repo_root, _retired_family_head)
    from .intent_trace import resolve_origin_idea

    idea = resolve_origin_idea(graph, graph.require(mission_id))
    if idea is None:
        return False
    if _retired_family_head(graph, idea) is not None:
        return True
    text = idea.payload.get("text")
    repository = _idea_repo_root(idea)
    if not isinstance(text, str) or not text or not repository:
        return False
    family = _idea_family_ids(graph, idea)
    return any(
        queued.id > idea.id and queued.id not in family
        and _idea_repo_root(queued) == repository
        for queued in graph.iter_type(
            "Idea", payload={"status": "queued", "text": text})
    )


def diagnose_mission(
    service, graph, mission_id: str, *, repo_root: str | None = None,
) -> RecoveryDiagnosis | None:
    """The one entry point: at most one stable, budgeted diagnosis, or None
    when this mission is not in a state the recovery doctrine covers."""
    detail = service.show(mission_id)
    state = detail.get("state")
    if state not in STUCK_STATES:
        return None
    if _origin_idea_replaced(graph, mission_id):
        return None
    if state == "APPROVED":
        hint = service.recovery_hint(mission_id)
        if not hint.get("recovery_code"):
            return None
        return _escalation(mission_id, "launch_approval_invalid", str(hint["reason"]),
            evidence={"state": state, "recovery_code": hint["recovery_code"],
                      "mission_digest": detail.get("mission_digest"),
                      "decision_id": detail.get("decision_id"), "run_id": detail.get("run_id")})
    blocked_reason = str(detail.get("blocked_reason") or "")
    mission_payload = detail.get("mission") or {}
    conversation_id = detail.get("conversation_id")
    bundle = collect_mission_bundle(graph, mission_id)
    run_bundle = bundle.runs[-1] if bundle.runs else None
    state_root = getattr(service, "state_root", None)
    if state_root is not None:
        state_root = Path(state_root)

    recovery_hint = service.recovery_hint(mission_id)
    if state == "RECOMPOSE_BLOCKED":
        result = _diagnose_recompose_blocked(
            mission_id, blocked_reason, bundle, recovery_hint)
    else:
        result = (
            _diagnose_invalid_receipt(mission_id, detail, recovery_hint)
            or _diagnose_infrastructure_death(
                mission_id, detail, recovery_hint, run_bundle, state_root)
            or _diagnose_review_infrastructure(
                mission_id, run_bundle, conversation_id, recovery_hint)
            or _diagnose_overseer_rejection(
                mission_id, run_bundle, conversation_id)
            or _diagnose_hazardous_lane(
                mission_id, mission_payload, repo_root, conversation_id)
        )
    if result is None:
        result = _escalation(
            mission_id, "unknown",
            "No recognized recovery pattern matched the observed evidence; "
            "this needs your direct attention.",
            evidence={"state": state, "blocked_reason": blocked_reason})
    return _apply_budget(graph, result)


def diagnosis_view(diagnosis: RecoveryDiagnosis) -> dict:
    """The bounded, JSON-serializable shape placed in Brain's sensed state
    and prompt context.

    Pure: carries the stable evidence digest but never an Event id -- Brain
    materializes the durable diagnosis Event separately, once authority is
    confirmed, so sensing itself never writes.
    """
    return {**diagnosis_payload(diagnosis), "digest": evidence_digest(diagnosis)}


__all__ = [
    "DIAGNOSIS_EVENT_KIND", "DISPOSITIONS", "STUCK_STATES",
    "RecoveryDiagnosis", "attempts_consumed", "diagnose_mission",
    "automatic_proposal", "diagnosis_payload", "diagnosis_view", "evidence_digest",
    "read_run_outcome", "record_diagnosis_event",
]
