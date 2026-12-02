"""The legal mission state machine — AOSV1-026, the E03 keystone.

One canonical, machine-readable table of every allowed mission state
transition, its triggering command or observation, and its guard. This
module is pure data + checking: it performs no I/O and mutates nothing.
The follow-up wiring mission routes ``MissionService._set_state`` through
``check_transition`` so an illegal transition becomes a stable error
instead of a silent write (the brutal review's "recorded carefully,
enforced loosely" finding).

The table is EMPIRICAL: it was reconciled against every state write in
service.py and the recorded state sequences of the first ~90 real
missions in the canonical graph (2026-07-17..19), including the recovery
and retry re-entry loops those missions actually exercised.
"""

from __future__ import annotations

from typing import FrozenSet, Mapping, Tuple

# -- states ----------------------------------------------------------------

SPEC_READY = "SPEC_READY"
APPROVED = "APPROVED"
RUNNING = "RUNNING"
VERIFYING = "VERIFYING"
REVIEWING = "REVIEWING"
WAITING = "WAITING"
DRAFT_READY = "DRAFT_READY"
MERGED = "MERGED"
ALREADY_SATISFIED = "ALREADY_SATISFIED"
FAILED = "FAILED"
RECOVERY_REQUIRED = "RECOVERY_REQUIRED"
CANCELLED = "CANCELLED"
RECOMPOSE_BLOCKED = "RECOMPOSE_BLOCKED"

STATES: FrozenSet[str] = frozenset({
    SPEC_READY, APPROVED, RUNNING, VERIFYING, REVIEWING, WAITING,
    DRAFT_READY, MERGED, ALREADY_SATISFIED, FAILED, RECOVERY_REQUIRED,
    CANCELLED, RECOMPOSE_BLOCKED,
})

#: States in which the pipeline owns the mission (a run or its aftermath
#: is in flight). NOTE: this is a classification bucket, not the admission
#: lease set — `MissionService._ACTIVE_STATES` (RUNNING/VERIFYING/REVIEWING,
#: no WAITING) is what actually holds leases and engine slots.
ACTIVE_STATES: FrozenSet[str] = frozenset({
    RUNNING, VERIFYING, REVIEWING, WAITING,
})

#: States a mission can rest in indefinitely without attention.
RESTING_STATES: FrozenSet[str] = frozenset({SPEC_READY, APPROVED, DRAFT_READY})

#: States that demand operator or machinery recovery to progress.
#: RECOMPOSE_BLOCKED's recovery target is DRAFT_READY, not the pre-run
#: states FAILED/RECOVERY_REQUIRED recover into: the PR is already
#: delivered, so "recovery" here means retrying the merge-time reverify,
#: never re-running the mission.
STUCK_STATES: FrozenSet[str] = frozenset({
    FAILED, RECOVERY_REQUIRED, RECOMPOSE_BLOCKED})

#: No transition ever leaves this state. Corrections are superseding
#: missions, never resurrection (append-only doctrine).
FINAL_STATES: FrozenSet[str] = frozenset({MERGED, ALREADY_SATISFIED, CANCELLED})

# -- the table -------------------------------------------------------------
# (from_state, to_state) -> frozenset of triggers that legally cause it.
# Trigger vocabulary (commands are operator/API verbs; observations are
# pipeline facts):
#   approve            approve_mission with a matching digest
#   amendment_approved ceiling-amendment Decision answered approve
#   amendment_rejected ceiling-amendment Decision answered reject
#   admission          dispatcher admits (or re-queues) an APPROVED mission
#   launch             start_run allocates worktree + spawns the engine
#   launch_failed      allocation/spawn machinery itself failed
#   verify_begin       candidate head produced; verification starts
#   verify_infra_fail  verification machinery (not the code) failed
#   verification_failed the verified commands themselves failed
#   review_begin       verification green; independent review starts
#   review_infra_fail  no reviewer completed (infra-shaped verdict)
#   fix_run            legacy replay only: retired auto-fix re-entered execution
#   deliver_wait       delivery blocked on an external wait (push/PR)
#   delivery_blocked   no GitHub origin: the branch is only ready locally
#   delivery_failed    the delivery remote itself failed
#   delivered          draft PR recorded (auto-merge may follow)
#   provider_failed    engine process died on provider/auth/transport
#   supervisor_lost    the run's supervisor or process record vanished
#   fix_exhausted      legacy replay only: retired auto-fix budget was spent
#   overseer_blocked   substantive review block; the effort stops failed
#   path_violation     candidate wrote outside writable_paths
#   hard_violation     candidate breached a hard mechanical size bound
#   candidate_changed  the bound worktree moved under a committed stage
#   amendment_requested completed candidate exceeded its approved ceiling
#   no_changes         run finished producing no candidate changes
#   already_satisfied  a no-change completion claim passed the mission's own
#                      verification commands on its approved base; a distinct
#                      non-failure terminal, not a gloss on FAILED or MERGED
#   already_satisfied_claim_rejected  an AGENTOS-NO-CHANGES claim was
#                      mechanically replayed against the mission's own
#                      verification_commands on base_commit and did not pass
#                      (or none were declared); the settlement is refused
#   run_cancelled      the supervisor reported the run cancelled
#   retry_run          operator/API starts one explicit new effort
#   retry_pipeline     operator/API pipeline resume on the repaired head
#   cancel             operator/API cancel or supersession by revised spec
#   reconcile          restart reconciliation re-adopts an orphaned state
#   merge_finalized    the delivered PR durably merged (merge Receipt exists);
#                      the mission closes out — displayed state stays MERGED
#   delivery_closed    the delivered PR was observed closed without merging;
#                      the mission closes out without implying success
#   verification_failed (DRAFT_READY, RECOMPOSE_BLOCKED) reuses this
#                      existing trigger for a distinct fact: a guarded-lane
#                      mission's own verification_commands, replayed against
#                      its textually-clean composition onto current
#                      origin/main, stayed red through the one allowed
#                      recompose-and-reverify retry (workflow.py's trigger
#                      vocabulary is not writable in this slice, so the row
#                      reuses the already-classified OBSERVATION trigger
#                      rather than inventing an unclassified one)
# AOSV1-027 widened the empirical table: wiring `MissionService` through the
# reducer surfaced legal edges the first ~90 missions had not yet recorded
# (delivery retries, amendment requests, orphan resumes, supervisor loss).
# Every trigger below is exercised by a real service call site or by the
# reducer's coverage test; nothing here is speculative.
TRANSITIONS: Mapping[Tuple[str, str], FrozenSet[str]] = {
    (SPEC_READY, APPROVED): frozenset({"approve"}),
    (SPEC_READY, CANCELLED): frozenset({"cancel"}),

    (APPROVED, APPROVED): frozenset({"admission"}),  # queue/waiting:engine re-record
    (APPROVED, RUNNING): frozenset({"launch"}),
    # supervisor_lost from APPROVED: a Best-of-N candidate's supervisor can
    # die before the cohort resolves and the mission ever reaches RUNNING
    # (service._start_run_admitted's CohortInterrupted path). First observed
    # live 2026-08-31 in a Fly bench cell; the trigger raced TransitionError
    # and masked recovery.
    (APPROVED, RECOVERY_REQUIRED): frozenset({"launch_failed", "supervisor_lost"}),
    (APPROVED, CANCELLED): frozenset({"cancel"}),

    (RUNNING, RUNNING): frozenset({"reconcile"}),
    (RUNNING, VERIFYING): frozenset({"verify_begin"}),
    (RUNNING, WAITING): frozenset({"amendment_requested"}),
    # (RUNNING, FAILED, no_changes) deleted: owner audit 2026-08-03, read-only
    # over the canonical Epoch-2 graph, found exactly ONE Event with trigger
    # `no_changes` (01KZ27JHJMJRHZ, mission 01KZ272F01HZWFPZ3R269HFX3Y), and
    # its prior_state was VERIFYING, not RUNNING; zero RUNNING-sourced uses
    # exist. The Epoch-1 archive predates the trigger's introduction and
    # cannot reach current-epoch replay (genesis anchor). This row was dead:
    # the only emitter (service.py, in the verify-entry path) always fires
    # after `enter_verifying` has already committed RUNNING->VERIFYING, so
    # the live prior_state there is VERIFYING, never RUNNING. (VERIFYING,
    # FAILED) below already carries `no_changes`.
    (RUNNING, FAILED): frozenset({"provider_failed"}),
    (RUNNING, RECOVERY_REQUIRED): frozenset({
        "path_violation", "hard_violation", "supervisor_lost",
        "inspection_failed"}),
    (RUNNING, APPROVED): frozenset({"retry_run"}),
    (RUNNING, CANCELLED): frozenset({"cancel", "run_cancelled"}),

    (VERIFYING, VERIFYING): frozenset({"retry_pipeline"}),
    # fix_run replay row: owner audit 2026-08-05, read-only over the
    # canonical Epoch-2 graph, found 14 Events with trigger `fix_run`
    # (7 VERIFYING->RUNNING, 7 REVIEWING->RUNNING) that the live graph
    # replays; retired auto-fix writes no new ones. The epoch-3 cut is this
    # row's demolition event.
    (VERIFYING, RUNNING): frozenset({"fix_run"}),
    (VERIFYING, REVIEWING): frozenset({"review_begin"}),
    (VERIFYING, WAITING): frozenset({"amendment_requested"}),
    (VERIFYING, FAILED): frozenset({
        "verify_infra_fail", "verification_failed", "no_changes",
        "already_satisfied_claim_rejected"}),
    # fix_exhausted replay row: owner audit 2026-08-05, same read-only scan,
    # found 6 Events with trigger `fix_exhausted` reaching RECOVERY_REQUIRED
    # from VERIFYING/REVIEWING/WAITING/FAILED that the live graph replays;
    # retired auto-fix writes no new ones. The epoch-3 cut is this row's
    # demolition event.
    (VERIFYING, RECOVERY_REQUIRED): frozenset({
        "fix_exhausted", "launch_failed", "hard_violation", "candidate_changed",
        "inspection_failed"}),
    (VERIFYING, CANCELLED): frozenset({"cancel"}),
    # A verified no-change claim is distinct from a merge: the approved base
    # already satisfies the requested outcome, so no candidate or pull request
    # is fabricated.
    (VERIFYING, ALREADY_SATISFIED): frozenset({"already_satisfied"}),

    (REVIEWING, VERIFYING): frozenset({"retry_pipeline"}),
    # fix_run replay row: the other half of the 14-Event count audited on
    # the (VERIFYING, RUNNING) row above; same demolition event.
    (REVIEWING, RUNNING): frozenset({"fix_run"}),
    (REVIEWING, WAITING): frozenset({
        "deliver_wait", "delivery_blocked", "amendment_requested"}),
    (REVIEWING, DRAFT_READY): frozenset({"delivered"}),
    (REVIEWING, FAILED): frozenset({
        "review_infra_fail", "verify_infra_fail", "verification_failed",
        "overseer_blocked"}),
    # fix_exhausted replay row: part of the 6-Event count audited on the
    # (VERIFYING, RECOVERY_REQUIRED) row above; same demolition event.
    (REVIEWING, RECOVERY_REQUIRED): frozenset({
        "overseer_blocked", "fix_exhausted", "launch_failed", "hard_violation",
        "candidate_changed", "delivery_failed", "inspection_failed"}),
    (REVIEWING, CANCELLED): frozenset({"cancel"}),

    (WAITING, VERIFYING): frozenset({"amendment_approved", "retry_pipeline"}),
    (WAITING, WAITING): frozenset({"amendment_requested", "delivery_blocked"}),
    (WAITING, DRAFT_READY): frozenset({"delivered"}),
    (WAITING, FAILED): frozenset({"provider_failed", "amendment_rejected"}),
    # fix_exhausted replay row: part of the 6-Event count audited on the
    # (VERIFYING, RECOVERY_REQUIRED) row above; same demolition event.
    (WAITING, RECOVERY_REQUIRED): frozenset({
        "fix_exhausted", "hard_violation", "candidate_changed",
        "delivery_failed", "inspection_failed"}),
    (WAITING, MERGED): frozenset({"merge_finalized"}),
    (WAITING, CANCELLED): frozenset({"cancel"}),

    # Retry lattice: a fresh run resets the lineage; a pipeline resume
    # re-enters mid-pipeline on the repaired head.
    (FAILED, APPROVED): frozenset({"retry_run", "amendment_approved"}),
    (FAILED, RUNNING): frozenset({"retry_run"}),
    (FAILED, VERIFYING): frozenset({"retry_pipeline"}),
    (FAILED, WAITING): frozenset({
        "amendment_requested", "deliver_wait", "delivery_blocked"}),
    (FAILED, FAILED): frozenset({"retry_run", "provider_failed"}),
    (FAILED, DRAFT_READY): frozenset({"retry_pipeline", "delivered"}),
    # fix_exhausted replay row: part of the 6-Event count audited on the
    # (VERIFYING, RECOVERY_REQUIRED) row above; same demolition event.
    (FAILED, RECOVERY_REQUIRED): frozenset({
        "retry_pipeline", "fix_exhausted", "hard_violation",
        "candidate_changed", "delivery_failed"}),
    (FAILED, CANCELLED): frozenset({"cancel"}),

    (RECOVERY_REQUIRED, APPROVED): frozenset({"retry_run", "amendment_approved"}),
    # retry_pipeline here resumes a succeeded remote run from the candidate
    # already collected into the core's repository (remote_poll.collected);
    # the engine does not run again.
    (RECOVERY_REQUIRED, RUNNING): frozenset({"retry_run", "retry_pipeline"}),
    (RECOVERY_REQUIRED, VERIFYING): frozenset({"retry_pipeline"}),
    (RECOVERY_REQUIRED, WAITING): frozenset({
        "amendment_requested", "delivery_blocked"}),
    (RECOVERY_REQUIRED, DRAFT_READY): frozenset({
        "retry_pipeline", "delivered"}),
    (RECOVERY_REQUIRED, RECOVERY_REQUIRED): frozenset({
        "retry_pipeline", "hard_violation", "candidate_changed",
        "delivery_failed"}),
    (RECOVERY_REQUIRED, FAILED): frozenset({"retry_run", "provider_failed"}),
    (RECOVERY_REQUIRED, CANCELLED): frozenset({"cancel"}),

    # DRAFT_READY exits are supersession (cancel, requires a superseded_by
    # reference), merge close-out (merge_finalized, requires a durable merge
    # Receipt), and observation of the delivered PR closing without merge
    # (delivery_closed). The CANCELLED merge row remains until the service
    # writer migrates to the new MERGED terminal in a later slice.
    #
    # merged-as-cancelled replay row: owner audit 2026-08-05, read-only over
    # the canonical Epoch-2 graph, found 3 Events where a DRAFT_READY
    # mission recorded `merge_finalized` while closing out as CANCELLED
    # (pre-migration service writer) that the live graph replays. The
    # epoch-3 cut is this row's demolition event, once the writer fully
    # migrates to the (WAITING, MERGED) terminal.
    (DRAFT_READY, CANCELLED): frozenset({
        "cancel", "delivery_closed", "merge_finalized"}),
    (DRAFT_READY, MERGED): frozenset({"merge_finalized"}),
    (DRAFT_READY, RECOMPOSE_BLOCKED): frozenset({"verification_failed"}),

    # RECOMPOSE_BLOCKED exits are a manual retry back to DRAFT_READY (the PR
    # is still delivered; the unchanged candidate must retain valid verification
    # and independent review) or giving up via cancel with a reason. Each retry
    # authorizes one composition attempt; failure parks again. Changed candidates
    # require a successor. No automatic recovery/fix-forward path spawns here.
    (RECOMPOSE_BLOCKED, DRAFT_READY): frozenset({"retry_pipeline"}),
    (RECOMPOSE_BLOCKED, CANCELLED): frozenset({"cancel"}),
}

TRIGGERS: FrozenSet[str] = frozenset(
    t for ts in TRANSITIONS.values() for t in ts)


class TransitionError(ValueError):
    """An illegal mission state transition. ``code`` is stable."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail


def check_transition(prior: str, new: str, trigger: str | None) -> None:
    """Raise ``TransitionError`` unless prior→new (via trigger) is legal."""
    if prior not in STATES:
        raise TransitionError("transition.unknown_state", f"prior {prior!r}")
    if new not in STATES:
        raise TransitionError("transition.unknown_state", f"new {new!r}")
    if prior in FINAL_STATES:
        raise TransitionError(
            "transition.from_final",
            f"{prior} is final; corrections are superseding missions")
    allowed = TRANSITIONS.get((prior, new))
    if allowed is None:
        raise TransitionError(
            "transition.illegal_pair", f"{prior} -> {new} is never legal")
    if trigger is not None and trigger not in allowed:
        raise TransitionError(
            "transition.wrong_trigger",
            f"{prior} -> {new} requires one of {sorted(allowed)}, got {trigger!r}")


def legal_targets(prior: str) -> FrozenSet[str]:
    """Every state legally reachable from ``prior`` in one transition."""
    return frozenset(b for (a, b) in TRANSITIONS if a == prior)


def as_table() -> list[dict]:
    """The complete table as JSON-ready rows (docs + cockpit rendering)."""
    return [
        {"from": a, "to": b, "triggers": sorted(ts)}
        for (a, b), ts in sorted(TRANSITIONS.items())
    ]
