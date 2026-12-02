"""Recovery doors out of RECOMPOSE_BLOCKED, lifted out of MissionService.

Mission 01M2P4G8DVPW704JE7N5093TWE (2026-09-16) delivered the manual
composition retry and the cancellation door but grew agentos/service.py
past its line ceiling; the policy and the two doors live here and the
service keeps one-line delegations. ``RecoveryEligibility`` and
``PullRequestRecord`` come from the service at call time to avoid an
import cycle."""
from __future__ import annotations

from .errors import ServiceError
from .mission_contract import mission_contract
from .storage.project_graph import ProjectGraph


def _service_types():
    from .service import PullRequestRecord, RecoveryEligibility
    return PullRequestRecord, RecoveryEligibility


class ManualComposition:
    """Request-local native delivery view: one fresh gate, unchanged authority."""

    def __init__(self, service):
        self.service = service

    def __getattr__(self, name):
        return getattr(self.service, name)

    def _prior_blocked_composition(self, run, pr, inputs):
        return None

    def _record_prospective_merge_gate(self, run, pr, evidence):
        from .storage.delivery_execution import GateBlocked
        proof = self.service._record_prospective_merge_gate(run, pr, evidence)
        if evidence.get("disposition") != "green":
            raise GateBlocked({"merged": False, "reason": evidence.get("disposition"),
                               "blocker": "composition_gate", "evidence": evidence})
        return proof


def recovery_eligibility(run, review) -> "RecoveryEligibility":
    """Policy for the two manual doors out of RECOMPOSE_BLOCKED."""
    _, RecoveryEligibility = _service_types()
    present, outcome, candidate_available, _, *inspection = run
    inspection_certain = inspection[0] if inspection else True
    reviewed_head = inspection[2] if len(inspection) > 2 else None
    observed_head = inspection[3] if len(inspection) > 3 else None
    candidate_dirty = inspection[4] if len(inspection) > 4 else None
    if not present:
        return RecoveryEligibility(
            "cancel", "The blocked composition has no recorded run; preserve "
            "the candidate and create a superseding mission.")
    if outcome != "succeeded":
        return RecoveryEligibility(
            "cancel", "The blocked composition's run is not recorded as "
            "succeeded; preserve the candidate and create a superseding "
            "mission.")
    if not candidate_available:
        return RecoveryEligibility(
            "cancel", "The retained candidate worktree is unavailable; create "
            "a superseding mission.")
    if not inspection_certain:
        return RecoveryEligibility(
            "cancel", "The retained candidate could not be inspected safely; "
            "preserve it and create a superseding mission.")
    identity = candidate_identity_eligibility(
        reviewed_head, observed_head, candidate_dirty)
    if identity.retry_pipeline != "eligible":
        return identity
    if not all(review[:2]) or any(review[2:]):
        return RecoveryEligibility(
            "cancel", "Recorded verification and independent review do not "
            "validate the retained candidate; preserve it and create a "
            "superseding mission. Cancellation remains available with a reason.")
    return identity


def candidate_identity_eligibility(
    reviewed_head, observed_head, candidate_dirty,
) -> "RecoveryEligibility":
    """Whether the retained Git identity still carries its recorded review."""
    _, RecoveryEligibility = _service_types()
    if not reviewed_head:
        return RecoveryEligibility(
            "cancel", "No approved reviewed head is recorded for the blocked "
            "composition; preserve the candidate and create a superseding "
            "mission.")
    if candidate_dirty is not False:
        return RecoveryEligibility(
            "cancel", f"The retained candidate is dirty and cannot be rebound "
            f"to reviewed head {reviewed_head}; preserve it and create a "
            "superseding mission.", rejection_code="retry.recompose_candidate_changed")
    if observed_head != reviewed_head:
        return RecoveryEligibility(
            "cancel", f"The retained candidate head {observed_head or 'unknown'} "
            f"does not match reviewed head {reviewed_head}; preserve it and "
            "create a superseding mission.", rejection_code="retry.recompose_candidate_changed")
    return RecoveryEligibility(
        "retry_pipeline",
        f"The retained candidate is clean at reviewed head {reviewed_head}; "
        "retry_pipeline requests one new prospective composition check "
        "without replaying verification or review.",
        retry_pipeline="eligible",
    )




def retry_blocked(service, mission_id: str, row: dict) -> dict:
    """Consume one explicit request under the existing landing mutex and CAS."""
    mission = service.graph.require(mission_id)
    # Read through the parsed contract: the mission-get census ratchets
    # raw payload reads of mission keys down (tests/test_mission_contract).
    binding = mission_contract(mission.payload).repository
    lock = service._repo_merge_lock(
        {"root": binding.root, "slug": binding.slug})
    if not lock.acquire(blocking=False):
        raise ServiceError("retry.merge_busy")
    try:
        service._require_recovery_eligibility(
            service._recovery_eligibility(mission_id, row=row), "retry_pipeline")
        service._command(
            mission_id, "DRAFT_READY", trigger="retry_pipeline",
            cursor=service._cursor_for(mission_id, row), run_id=row["run_id"],
            blocked="Manual composition attempt; another attempt requires an explicit retry.",
        )
        result = {"merged": False, "reason": "composition_attempt_interrupted"}
        try:
            service._event(row["run_id"], "recovery.pipeline_resumed", {
                "source_state": "RECOMPOSE_BLOCKED", "action": "fresh_composition_check"})
            result = service.merge_delivered(
                mission_id, delegated_by="retry_pipeline",
                fresh_composition_check=True)
        finally:
            current = service._mission_row(mission_id)
            if current["state"] == "DRAFT_READY":
                service._observe(
                    mission_id, "RECOMPOSE_BLOCKED", trigger="verification_failed",
                    cursor=service._cursor_for(mission_id, current), run_id=row["run_id"],
                    blocked=f"Manual composition stopped: {result.get('reason', 'unmerged')}; "
                            "another attempt requires an explicit retry.",
                )
        view = service.show(mission_id)
        if not result.get("merged"):
            view["merge_attempt"] = result
        return view
    finally:
        lock.release()

def retry_native_composition(service, row: dict, delegated_by: str) -> dict:
    """Issue a fresh card through the native fenced, one-attempt executor."""
    PullRequestRecord, _ = _service_types()
    from .storage.delivery_execution import resume
    from .storage.delivery_recovery_cards import episode
    from .storage.delivery_settlement import binding
    with service.graph.transaction() as tx:
        mission, run, pr = binding(tx, row["run_id"])
        record = PullRequestRecord(
            number=pr.payload["number"], url=pr.payload["url"],
            repository=pr.payload["repository"], base_branch="main",
            head_branch=pr.payload["head_branch"],
            head_commit=pr.payload["head_commit"], is_draft=True)
        payload = episode(tx, mission.id, run.id, record, mode="merge", live={})[3]
        card = tx.put_node("Decision", payload, {"creator": "agentos", "mission": mission.id})
        tx.put_edge(card.id, mission.id, "decides")
    consumed = resume(ManualComposition(service), card, mission.id,
                      approver=delegated_by, wait=True)
    receipt = service._receipt_for(run.id, "merge")
    return {"merged": receipt is not None,
            "reason": "delivery_attempt_recorded" if consumed else "merge_busy"}


def hint_reason(row: dict, reason: str) -> str:
    """The recovery hint's extra sentence for a blocked composition."""
    if row["state"] == "RECOMPOSE_BLOCKED":
        reason += " Cancel with a reason to close out; recovery is manual only."
    return reason


def route_manual(service, row: dict, fresh_composition_check: bool, delegated_by: str):
    """A blocked manual composition waits for an explicit retry; a fresh
    native check goes through the one-attempt executor. None: not ours."""
    manual = str(row.get("blocked_reason") or "").startswith("Manual composition")
    if manual and not fresh_composition_check:
        return {"merged": False, "reason": "manual_composition_required"}
    if fresh_composition_check and isinstance(service.graph, ProjectGraph):
        return retry_native_composition(service, row, delegated_by)
    return None


def attempt_view(service, fresh_composition_check: bool):
    """The delivery view for one attempt: a fresh check ignores prior blocks."""
    if not fresh_composition_check:
        return service
    import copy
    attempt = copy.copy(service)
    attempt._prior_blocked_composition = lambda run, pr, inputs: None
    return attempt


def fresh_gate_block(fresh_composition_check: bool, gate: dict):
    """A fresh check that is not green ends the attempt with the gate evidence."""
    if fresh_composition_check and gate.get("disposition") != "green":
        return {"merged": False, "reason": gate.get("disposition"),
                "blocker": "composition_gate", "evidence": gate}
    return None


def prior_block(service, run, pr, inputs, fresh_composition_check: bool):
    """The earlier blocked composition, unless this attempt is a fresh check."""
    if fresh_composition_check:
        return None
    return service._prior_blocked_composition(run, pr, inputs)

