"""Explicit opt-in Best-of-N candidate selection.

A mission with ``best_of_n: true`` in its approved payload runs independent
candidate attempts from the same approved base instead of one, ranks the
valid ones with the configured GradeScorer against every Mission success
criterion, and sends only the winner through the existing contained
verification, binding review, and delivery path. Every function here is
pure and hermetic: no graph, git, or network access. ``agentos.service``
supplies the I/O (worktree allocation, process spawn, GradeScorer calls)
and drives these functions to decide cohort size, candidate validity, the
winner, and what to clean up.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Callable, Mapping, Sequence

#: Default, regardless of reasoning effort or predecessor failures.
ORDINARY_TARGET = 1
#: Maximum requested by the existing digest-bound best_of_n opt-in.
OPT_IN_TARGET = 3

#: Degradation codes recorded on cohort evidence. Stable strings, never
#: raised as exceptions -- callers record them, they do not classify them.
SCORER_MISSING_DEGRADATION = "scorer_unavailable_at_launch"
SCORER_FAILED_DEGRADATION = "scorer_failed_after_launch"
ZERO_VALID_DEGRADATION = "zero_valid_candidates"

#: Recorded reason for every discarded candidate's outcome attribution: it
#: was never independently verified, so its Pass@1/oracle outcome is
#: genuinely unknown, not a verifier-derived proxy for ground truth.
UNKNOWN_OUTCOME_REASON = (
    "discarded Best-of-N candidate was never independently verified"
)


def is_opted_in(payload: Mapping[str, object]) -> bool:
    """Only a literal true in the approved payload requests parallel work."""
    return payload.get("best_of_n") is True


def cohort_target(payload: Mapping[str, object]) -> int:
    """Effort and retry history never increase the approved candidate count."""
    return OPT_IN_TARGET if is_opted_in(payload) else ORDINARY_TARGET


class CohortInterrupted(Exception):
    """A launched candidate's supervisor was lost before it reported any
    genuine terminal executor outcome.

    Raised by the service's cohort supervisor path; never constructed or
    inspected here beyond carrying the interrupted ordinal. Callers must
    route this to recovery -- never to the zero-valid-candidates ordinary-
    failure path, which presumes every candidate actually finished.
    """

    def __init__(self, ordinal: int) -> None:
        self.ordinal = ordinal
        super().__init__(f"best_of_n.cohort_interrupted:{ordinal}")


def cohort_interrupted(outcomes: Mapping[int, str | None]) -> bool:
    """True when at least one candidate never produced a genuine terminal
    executor outcome.

    A genuine terminal outcome is any recorded status string at all --
    "succeeded", "failed", "cancelled", whatever the executor actually
    reported. `None` means its supervisor was lost before it could report
    anything: infrastructure was interrupted mid-flight, not adjudicated by
    the executor. The zero-valid-candidates ordinary-failure rule must
    never fire on an interrupted cohort -- that is a recovery fact, never
    an ordinary failure, N=1 or N>1 alike.
    """
    return any(outcome is None for outcome in outcomes.values())


def cancellation_targets(launched_ordinals: Sequence[int]) -> tuple[int, ...]:
    """Every launched candidate a cohort cancellation or interruption must
    terminate: all of them, N=1 or N>1 alike.

    Unlike `cleanup_plan`, which spares a confirmed winner, cancellation
    and interruption have no winner yet to spare -- every live candidate
    process group must go down.
    """
    return tuple(launched_ordinals)


def cohort_owner_process(
    pid: int, identity_observer: Callable[[int], Mapping[str, object]],
) -> dict[str, object] | None:
    """Bind an in-flight cohort to the worker process that owns selection.

    A missing identity fails closed to no ownership claim. Reconciliation may
    then use its established crash-cleanup behavior instead of trusting a PID.
    """
    try:
        identity = dict(identity_observer(pid))
    except Exception:
        return None
    if identity.get("pid") != pid:
        return None
    return {"pid": pid, "process_identity": identity}


def cohort_owner_for_launch(
    payload: Mapping[str, object], *, remote_selected: bool,
    scorer_available: bool, pid: int,
    identity_observer: Callable[[int], Mapping[str, object]],
) -> dict[str, object] | None:
    """Return an exact owner only when the safe local cohort lane applies."""
    if remote_selected or not scorer_available or not is_opted_in(payload):
        return None
    return cohort_owner_process(pid, identity_observer)


def cohort_owner_alive(
    payload: Mapping[str, object],
    identity_matches: Callable[[int, dict[str, object]], bool],
) -> bool:
    """True only when a recorded cohort owner still has the same identity."""
    owner = payload.get("owner_process")
    if not isinstance(owner, Mapping):
        return False
    pid = owner.get("pid")
    identity = owner.get("process_identity")
    if (not isinstance(pid, int) or isinstance(pid, bool)
            or not isinstance(identity, dict)):
        return False
    return bool(identity_matches(pid, identity))


def live_cohort_owner_finding(
    payload: Mapping[str, object],
    identity_matches: Callable[[int, dict[str, object]], bool],
) -> dict[str, str] | None:
    """Bounded reconciliation finding while the exact owner still lives."""
    if not cohort_owner_alive(payload, identity_matches):
        return None
    return {
        "run": str(payload.get("run_id") or ""),
        "mission": str(payload.get("mission_id") or ""),
        "action": "best_of_n_cohort_owner_alive",
    }


def cohort_launch_payload(
    *, mission_id: str, run_id: str, at: str,
    owner_process: Mapping[str, object],
    identities: Mapping[int, "CandidateIdentity"], repository_root: str,
) -> dict[str, object]:
    """Durable launch marker written before any candidate allocation."""
    return {
        "kind": "best_of_n.cohort_launched", "at": at,
        "mission_id": mission_id, "run_id": run_id,
        "owner_process": dict(owner_process),
        "candidates": [
            {
                "ordinal": ordinal,
                "candidate_id": identity.candidate_id,
                "branch_name": identity.branch_name,
                "run_dir_name": identity.run_dir_name,
                "repository_root": repository_root,
            }
            for ordinal, identity in sorted(identities.items())
        ],
    }


def bounded_launch_count(target: int, capacity: int) -> int:
    """Cap `target` at whatever admission capacity is actually available.

    `capacity` is the number of ADDITIONAL slots free right now (the
    mission's own primary slot is assumed already admitted); a mission
    always launches at least its first candidate.
    """
    if target <= 1:
        return 1
    return 1 + max(0, min(target - 1, int(capacity)))


@dataclass(frozen=True)
class CandidateIdentity:
    """Naming for one candidate's fresh branch, run directory, and worktree.

    Every field is derived from the mission's reserved run id and the
    candidate's 1-based ordinal, so two candidates of the same cohort never
    collide and the same inputs always produce the same names (useful for
    reconciling a crashed cohort against the worktrees it actually left
    behind).
    """

    ordinal: int
    candidate_id: str
    branch_name: str
    run_dir_name: str


def candidate_identity(run_id: str, ordinal: int) -> CandidateIdentity:
    if ordinal < 1:
        raise ValueError("ordinal must be >= 1")
    candidate_id = f"{run_id}-c{ordinal}"
    return CandidateIdentity(
        ordinal=ordinal,
        candidate_id=candidate_id,
        branch_name=f"agentos/{run_id[:16]}-c{ordinal}",
        run_dir_name=candidate_id,
    )


@dataclass(frozen=True)
class CandidateInspection:
    """Whether one completed candidate may enter scoring at all."""

    ordinal: int
    valid: bool
    reasons: tuple[str, ...]


def _path_within_scope(path: str, writable_paths: Sequence[str]) -> bool:
    normalized = str(path).rstrip("/")
    for allowed in writable_paths:
        allowed_norm = str(allowed).rstrip("/")
        if normalized == allowed_norm or normalized.startswith(allowed_norm + "/"):
            return True
    return False


def inspect_candidate(
    ordinal: int, *, executor_outcome: str | None, base_commit: str,
    observed_base_ancestor: bool | None, writable_paths: Sequence[str],
    changed_paths: Sequence[str] | None,
) -> CandidateInspection:
    """Gate one completed candidate before it may be scored.

    Three independent facts must all hold: the executor itself reported
    success, the candidate's history is observably rooted at the approved
    base (`observed_base_ancestor`; `None` means inspection itself failed --
    treated as non-identity, not as a pass), and every changed path falls
    inside the mission's writable scope. This is a deliberately narrow
    pre-filter for cohort scoring, not a replacement for the existing
    contained-verification/binding-review pipeline the eventual winner still
    goes through unchanged.
    """
    reasons: list[str] = []
    if executor_outcome != "succeeded":
        reasons.append(f"executor_outcome:{executor_outcome}")
    if observed_base_ancestor is not True:
        reasons.append("base_identity_unconfirmed")
    if changed_paths is None:
        reasons.append("authority_bounds_unobserved")
    elif not writable_paths:
        if changed_paths:
            reasons.append("authority_bounds_violation")
    elif any(not _path_within_scope(path, writable_paths) for path in changed_paths):
        reasons.append("authority_bounds_violation")
    return CandidateInspection(
        ordinal=ordinal, valid=not reasons, reasons=tuple(reasons))


#: Stable context (mission goal/outcome/scope + this candidate's evidence)
#: comes first; the one thing that varies call-to-call for the SAME
#: candidate -- which criterion to grade -- comes last, so repeated calls
#: share the longest possible prompt prefix for provider-side caching.
CRITERION_SCORE_PROMPT = """%(mission_context)s

%(candidate_evidence)s

Grade this candidate against exactly the following success criterion on an \
A-T scale where T is the best possible grade (full, exact compliance) and \
A is the worst (complete failure). Respond with exactly one letter, \
nothing else.

Criterion: %(criterion)s
"""


def build_criterion_prompt(
    *, mission_context: str, candidate_evidence: str, criterion: str,
) -> str:
    return CRITERION_SCORE_PROMPT % {
        "mission_context": mission_context,
        "candidate_evidence": candidate_evidence,
        "criterion": criterion,
    }


def score_candidate(
    scorer, *, prompt_builder: Callable[[str], str],
    success_criteria: Sequence[str],
) -> dict[str, float]:
    """One `scorer.score(prompt)` call per success criterion.

    `prompt_builder(criterion)` renders that criterion's prompt (context
    first, criterion last -- see `build_criterion_prompt`). Propagates
    whatever the scorer raises; callers decide how to treat a scoring
    failure (see `select_winner`).
    """
    return {
        criterion: float(scorer.score(prompt_builder(criterion)).expected_score)
        for criterion in success_criteria
    }


def mean_criterion_score(criterion_scores: Mapping[str, float]) -> float | None:
    """The candidate's overall score, or `None` if it is not finite/absent.

    A non-finite mean (NaN, +-inf, or no criteria at all) is never treated
    as a real score -- `select_winner` excludes it from the max exactly like
    a candidate that failed to score at all.
    """
    if not criterion_scores:
        return None
    mean = math.fsum(criterion_scores.values()) / len(criterion_scores)
    return mean if math.isfinite(mean) else None


@dataclass(frozen=True)
class ScoredCandidate:
    ordinal: int
    criterion_scores: Mapping[str, float]
    mean_score: float | None


@dataclass(frozen=True)
class SelectionResult:
    """The outcome of ranking one cohort's valid candidates.

    `selected_ordinal` is `None` only when `valid_ordinals` was empty
    (`zero_valid`); callers must then run the ordinary single-candidate
    failure path instead of promoting anything. `scorer_degraded` is true
    whenever the winner was NOT chosen by comparing scores -- either the
    scorer raised mid-cohort, or every observed mean was non-finite -- and
    the first (lowest-ordinal) valid candidate won by that fallback rule
    instead, never by any model-authored ranking.
    """

    selected_ordinal: int | None
    scored: tuple[ScoredCandidate, ...]
    scorer_degraded: bool
    degradation: str | None
    zero_valid: bool


def select_winner(
    valid_ordinals: Sequence[int], *, scorer,
    success_criteria: Sequence[str],
    prompt_builder_for: Callable[[int], Callable[[str], str]],
) -> SelectionResult:
    """Rank every valid candidate and pick the winner.

    A single valid candidate needs no scoring call at all. Otherwise every
    valid candidate is scored against every criterion; the highest finite
    mean wins, ties broken by the lowest ordinal (a deterministic,
    reproducible tie break, never a coin flip). A scorer exception, or a
    cohort where no candidate produced a finite mean, falls back to the
    first (lowest-ordinal) valid candidate and is recorded as degraded.
    """
    if not valid_ordinals:
        return SelectionResult(None, (), False, None, True)
    ordered = sorted(valid_ordinals)
    if len(ordered) == 1:
        return SelectionResult(ordered[0], (), False, None, False)
    scored: list[ScoredCandidate] = []
    try:
        for ordinal in ordered:
            criterion_scores = score_candidate(
                scorer, prompt_builder=prompt_builder_for(ordinal),
                success_criteria=success_criteria)
            scored.append(ScoredCandidate(
                ordinal=ordinal, criterion_scores=criterion_scores,
                mean_score=mean_criterion_score(criterion_scores)))
    except Exception:
        return SelectionResult(
            ordered[0], tuple(scored), True, SCORER_FAILED_DEGRADATION, False)
    finite = [(c.ordinal, c.mean_score) for c in scored if c.mean_score is not None]
    if not finite:
        return SelectionResult(
            ordered[0], tuple(scored), True, SCORER_FAILED_DEGRADATION, False)
    best_score = max(score for _, score in finite)
    winner = min(ordinal for ordinal, score in finite if score == best_score)
    return SelectionResult(winner, tuple(scored), False, None, False)


#: Observe-only mid-run trajectory scoring (distinct from the criterion-by-
#: criterion cohort scoring above): ONE aggregate GradeScorer call per
#: reached checkpoint, grading the in-progress prefix against every success
#: criterion at once. Context (mission + success criteria + observed
#: executor output) comes first, the fixed grading instruction last, for the
#: same provider-side-caching reason as `CRITERION_SCORE_PROMPT`.
CHECKPOINT_TRAJECTORY_PROMPT = """%(mission_context)s

Success criteria:
%(success_criteria)s

Executor output observed so far, through this checkpoint:
%(executor_output)s

This is an IN-PROGRESS, unfinished trajectory, not a final submission. Grade \
how well it is tracking toward satisfying ALL of the above success criteria \
taken together, on an A-T scale where T is the best possible grade (fully \
on track) and A is the worst (already failing every criterion). Respond \
with exactly one letter, nothing else.
"""


def build_checkpoint_trajectory_prompt(
    *, mission_context: str, success_criteria: Sequence[str],
    executor_output: str,
) -> str:
    return CHECKPOINT_TRAJECTORY_PROMPT % {
        "mission_context": mission_context,
        "success_criteria": "\n".join(f"- {c}" for c in success_criteria),
        "executor_output": executor_output,
    }


def score_checkpoint_trajectory(scorer, prompt: str) -> float | None:
    """One `scorer.score(prompt)` attempt; `None` for every degradation.

    An absent scorer (e.g. `ScorerUnavailable`, which carries no `score`
    method), a scorer exception, and a non-finite/non-float
    `expected_score` are all indistinguishable observe-only degradations
    here -- never raised, never retried by this function. The caller
    decides what "never retried" means durably (see
    `agentos.service.MissionService._checkpoint_trajectory_score`).
    """
    try:
        score = scorer.score(prompt).expected_score
    except Exception:
        return None
    if not isinstance(score, float) or not math.isfinite(score):
        return None
    return score


def cleanup_plan(
    all_ordinals: Sequence[int], selected_ordinal: int | None,
) -> tuple[int, ...]:
    """Every candidate ordinal that must be torn down: everyone else.

    Reused verbatim for cleanup triggered by selection, cancellation,
    terminal failure, and restart reconciliation -- the decision of WHICH
    candidates are unselected never depends on why cleanup is running.
    `selected_ordinal=None` (a crashed cohort reconciled before any winner
    was chosen) cleans up every candidate.
    """
    return tuple(o for o in all_ordinals if o != selected_ordinal)


def outcome_attribution(
    *, selected: bool, observed_success: bool | None,
) -> dict[str, object]:
    """Truthful Pass@1/oracle-success attribution for one candidate.

    A discarded candidate was never independently verified, so both fields
    are `unknown` with a reason -- never inferred from its scorer grade,
    which is a ranking signal, not ground truth. The selected candidate
    reports its real, observed outcome once known; before that it is also
    `unknown`, for a different, narrower reason.
    """
    if not selected:
        return {
            "pass_at_1": "unknown", "oracle_success": "unknown",
            "reason": UNKNOWN_OUTCOME_REASON,
        }
    if observed_success is None:
        return {
            "pass_at_1": "unknown", "oracle_success": "unknown",
            "reason": "selected candidate's outcome is not yet observed",
        }
    value = "succeeded" if observed_success else "failed"
    return {"pass_at_1": value, "oracle_success": value}


def build_cohort_evidence(
    *, target: int, candidates: Sequence[Mapping[str, object]],
    completed_ordinals: Sequence[int],
    degradations: Sequence[str],
    selection: SelectionResult,
    cleanup_results: Mapping[int, Mapping[str, object]],
    observed_success: bool | None,
) -> dict[str, object]:
    """Assemble the complete, credential-free cohort record.

    `candidates` is one identity dict per launched candidate (ordinal,
    candidate_id, branch_name, run_dir_name -- see `CandidateIdentity`,
    never a worktree's file contents or any secret). Every field the
    outcome requires Run evidence to carry is present here: target vs.
    actual cohort, every degradation, candidate identities, per-criterion
    scores, the selected ordinal, the scorer fallback flag, cleanup results,
    and per-candidate outcome attribution.
    """
    criterion_scores = {
        str(candidate.ordinal): dict(candidate.criterion_scores)
        for candidate in selection.scored
    }
    all_degradations = list(degradations)
    if selection.degradation is not None:
        all_degradations.append(selection.degradation)
    outcomes = {
        str(identity["ordinal"]): outcome_attribution(
            selected=identity["ordinal"] == selection.selected_ordinal,
            observed_success=(
                observed_success
                if identity["ordinal"] == selection.selected_ordinal else None),
        )
        for identity in candidates
    }
    return {
        "schema": "agentos-best-of-n-cohort.v1",
        "target": target,
        "launched": len(candidates),
        "completed": len(completed_ordinals),
        "candidates": [dict(identity) for identity in candidates],
        "degradations": all_degradations,
        "criterion_scores": criterion_scores,
        "selected_ordinal": selection.selected_ordinal,
        "scorer_degraded": selection.scorer_degraded,
        "cleanup_results": {
            str(ordinal): dict(result)
            for ordinal, result in cleanup_results.items()
        },
        "outcome_attribution": outcomes,
    }
