"""Recovery decisions over immutable observed mission facts."""
from dataclasses import dataclass
from . import recompose_recovery

@dataclass(frozen=True)
class RecoveryEligibility:
    """Immutable decision produced by the single recovery policy authority."""

    recommended_action: str | None
    reason: str
    retry_run: str = "ineligible"
    retry_pipeline: str = "ineligible"
    retry_delivery: str = "ineligible"
    rejection_code: str = "recovery.action_ineligible"


def _resume_reason(auto_fix_exhausted: bool, review_infra_failed: bool) -> str:
    if auto_fix_exhausted:
        return ("Automatic fixes are exhausted, but the retained candidate may have "
                "been repaired; resume verification and review.")
    if review_infra_failed:
        return ("Review infrastructure failed (the scorer or reviewer transport, not "
                "a finding); retry re-runs verification and review on the identical "
                "retained candidate.")
    return ("The executor succeeded and its candidate remains available; resume "
            "verification and review.")


def recovery_eligibility(
    mission, run, review, disposition=(None, False, None), *, dispatch_failed=False, dependency_repaired=False,
) -> RecoveryEligibility:
    """Pure recovery policy over normalized, immutable observed facts.

    ``mission``, ``run`` and ``review`` are value objects (tuples or frozen
    dataclasses) assembled by the service's read side.  This function performs
    no observation or mutation; it alone selects and admits recovery actions.

    ``dispatch_failed`` is true only when the mission has no recorded run
    *because* dispatch itself failed before ever reaching one (see
    `_DISPATCH_FAILURE_BLOCKED_PREFIXES`) — never for a run that once
    existed and is now unreadable. It changes only the no-run verdict below:
    a dispatch that never produced a run has no candidate or verification
    state to preserve, so retry_run (re-attempting dispatch unchanged) is
    always a safe, working door out, never a dead end.

    ``run``'s trailing inspection facts (index 7: ``executor_incomplete_
    explicit``, index 8: ``delivered_commit``) both stop recovery cold when
    true/set: an explicit executor self-report of unfinished work is never
    retried automatically, and a retained candidate whose exact patch
    already landed on origin/main has nothing left to recover — recommending
    retry_pipeline/retry_delivery there would only be futile or redundant.
    """
    state, approval_valid, reducer_final = mission
    present, outcome, candidate_available, auto_fix_exhausted, *inspection = run
    inspection_certain = inspection[0] if inspection else True
    infrastructure_shaped = inspection[1] if len(inspection) > 1 else True
    executor_incomplete = inspection[5] if len(inspection) > 5 else False
    executor_interrupted = inspection[6] if len(inspection) > 6 else False
    executor_incomplete_explicit = inspection[7] if len(inspection) > 7 else False
    delivered_commit = inspection[8] if len(inspection) > 8 else None
    approved, intact, *extra_review = review
    review_blocked, review_infra_failed = (*map(bool, extra_review), False, False)[:2]
    disposition_action, parked, successor = disposition
    if reducer_final:
        return RecoveryEligibility(
            None,
            "Cancelled missions are final; corrections require a superseding mission.",
            retry_run="reducer_finality_only",
        )
    if state == "RECOMPOSE_BLOCKED":
        return recompose_recovery.recovery_eligibility(run, review)
    if state not in ("FAILED", "RECOVERY_REQUIRED"):
        return RecoveryEligibility(
            None, "No recovery action is required for the current mission state.")
    if parked:
        return RecoveryEligibility(
            None, "Recovery was parked by the owner; no action is authorized.")
    if successor:
        return RecoveryEligibility(
            "close_out",
            f"Mission {successor} is the validated successor; close out this "
            "superseded mission.")
    if disposition_action == "replan_requested":
        return RecoveryEligibility(
            None, "Replanning was accepted; create and validate the superseding "
            "mission before closing this one out.")
    if not present:
        if dispatch_failed:
            return RecoveryEligibility(
                "retry_run",
                "Dispatch failed before a run was created, so there is no "
                "candidate or verification state to resume; retry_run "
                "re-attempts dispatch from the unchanged approval.",
                retry_run="eligible",
            )
        return RecoveryEligibility(
            None, "No run is recorded, so no supported recovery action is available.")
    if not inspection_certain:
        return RecoveryEligibility(
            None, "Git inspection is unavailable, so candidate and review integrity "
            "cannot be established safely; inspect the recorded Git failure before "
            "creating a superseding mission.")
    if executor_incomplete_explicit:
        return RecoveryEligibility(
            None,
            "The executor explicitly reported unfinished work (an "
            "`Incomplete:` admission); no recovery action is recommended "
            "until an operator reviews the retained candidate and replans.")
    if delivered_commit:
        return RecoveryEligibility(
            None,
            "An exact copy of the retained candidate's patch already "
            f"appears on origin/main at {delivered_commit}; the outcome "
            "appears delivered by that commit and should be audited "
            "before any recovery action runs.")
    if dependency_repaired and approval_valid and not disposition_action and not approved and outcome in ('failed', 'cancelled'):
        return RecoveryEligibility('retry_run',
            'Dependency runtime changed: the legacy pnpm cache-only violation can be retried '
            'from its approved base with managed caches. The failed checkout is retained.', retry_run='eligible')
    if approved and intact:
        return RecoveryEligibility(
            "retry_delivery",
            "The approved reviewed candidate is intact; retry delivery safely.",
            retry_delivery="eligible",
        )
    if disposition_action == "continue":
        return RecoveryEligibility(
            "continue",
            "Automatic fixes are exhausted for a light blocker; continue only "
            "with the owner's recorded authorization.")
    if disposition_action == "replan":
        return RecoveryEligibility(
            "replan",
            "Automatic fixes are exhausted for a behavioral or enforcement-heavy "
            "blocker; replan through a superseding mission.",
            retry_pipeline=(
                "eligible"
                if outcome == "succeeded" and candidate_available
                else "ineligible"
            ),
        )
    if executor_interrupted:
        return RecoveryEligibility(
            "retry_run",
            "The executor stopped while required background work was still "
            "running, so the candidate may be incomplete; retry_run starts "
            "a new execution instead of treating that partial candidate as "
            "finished.",
            retry_run="eligible",
        )
    if executor_incomplete:
        if outcome == "succeeded" and candidate_available:
            return RecoveryEligibility(
                "retry_pipeline",
                "This historical failure rejected only model-authored "
                "completion framing. The successful candidate remains "
                "available; retry_pipeline preserves it and resumes "
                "verification under the harness-owned protocol.",
                retry_pipeline="eligible",
            )
        return RecoveryEligibility(
            "retry_run",
            "This historical protocol failure has no retained candidate to "
            "verify; retry_run starts a new execution.",
            retry_run="eligible",
        )
    if outcome == "succeeded" and candidate_available:
        if review_blocked and not auto_fix_exhausted:
            # Re-running the pipeline re-reviews the identical candidate,
            # which can only re-block. The findings need a changed
            # candidate, not a changed verdict.
            return RecoveryEligibility(
                "replan",
                "The binding review blocked this candidate on substantive "
                "findings; retrying the pipeline would re-review the "
                "identical candidate. Create a corrective replan (reply "
                "into the planning conversation) that starts from the "
                "retained candidate and addresses the findings.",
                retry_pipeline="ineligible",
            )
        return RecoveryEligibility(
            "retry_pipeline", _resume_reason(auto_fix_exhausted, review_infra_failed),
            retry_pipeline="eligible")
    if (infrastructure_shaped and approval_valid
            and outcome in (
                None, "failed", "lost", "cancelled", "empty", "provider_failed",
            )):
        return RecoveryEligibility(
            "retry_run",
            "The infrastructure-shaped run failure produced no resumable candidate "
            "and approval is still valid; retrying does not consume the automatic-fix "
            "budget.",
            retry_run="eligible",
        )
    return RecoveryEligibility(
        None, "Known recovery preconditions do not hold; inspect the event and run "
        "log before creating a superseding mission.")




#: retry_pipeline's refusal when a failed Build's candidate check fails
#: (agentos/storage/failed_pipeline.py claim, pipeline_restart.py require_candidate).
CANDIDATE_CHANGED = "storage.pipeline_restart_candidate_changed"
_EXHAUSTED_MARKERS = ("auto-fix exhausted", "automatic correction limit reached")


def retry_admitted(eligibility, row, action, candidate_matches) -> bool:
    """Whether recovery admits ``action`` for the Build in ``row``.

    It adds two rules to the eligibility verdict. An exhausted Build keeps a
    fresh-lineage retry_run door while retry_pipeline is eligible. A failed
    Build's retry_pipeline also needs the candidate check that retry_pipeline
    enforces. ``candidate_matches(row)`` regenerates a change manifest, so it
    runs only for that retry_pipeline case.
    """
    if action == "retry_run" and eligibility.retry_pipeline == "eligible" and any(
            marker in str(row.get("blocked_reason") or "") for marker in _EXHAUSTED_MARKERS):
        return True
    if getattr(eligibility, action) != "eligible":
        return False
    return (action != "retry_pipeline" or row["state"] not in ("FAILED", "RECOVERY_REQUIRED")
            or bool(candidate_matches(row)))


def resumable_hint(hint, row, eligibility, candidate_matches) -> dict:
    """``hint``, unless it offers a failed Build a retry_pipeline that the
    candidate check would refuse. Then it offers retry_run when recovery
    admits it, otherwise replan, and names the changed candidate.

    Builds 01M6WRVYAW and 01M6WQ0RY8 (2026-11-08) were offered a resume that
    retry_pipeline refused. The candidate check runs only for a hint that
    says retry_pipeline, so other hints and list rows never pay for it.
    """
    if (hint.get("recommended_action") != "retry_pipeline"
            or row["state"] not in ("FAILED", "RECOVERY_REQUIRED") or candidate_matches(row)):
        return hint
    retry_run = retry_admitted(eligibility, row, "retry_run", candidate_matches)
    return {"recommended_action": "retry_run" if retry_run else "replan",
            "recovery_code": CANDIDATE_CHANGED,
            "reason": (f"The retained candidate of run {row.get('run_id')} has changed: it is "
                       "uncommitted, edited, or has no recorded manifest binding at its "
                       f"current head. retry_pipeline would refuse it ({CANDIDATE_CHANGED}). " + (
                           "retry_run starts a fresh execution from the approved spec."
                           if retry_run else
                           "Replan through a superseding mission that starts from the "
                           "retained candidate."))}
