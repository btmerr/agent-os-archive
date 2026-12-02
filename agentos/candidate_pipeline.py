"""Candidate admission and verification pipeline for one completed run.

This module owns the flow from candidate admission through verification:
lane and fast-path resolution, candidate stats, overseer live and envelope
assessment, the enter-verification decision, the harness commit of a dirty
worktree, the no-change settle signal, changed-manifest generation with
artifact policy, doc-claim verification, the move-only proof, impacted
verification execution, the Evidence node and verification receipts, the
network-envelope amendment signal, the amendment binding re-check after
verification, and the post-commit re-observation and re-verification.

It returns frozen typed results (:class:`CandidateAdmission` and
:class:`VerificationOutcome`) instead of issuing lifecycle transitions.
The MissionService consumer applies every returned :class:`Disposition`
through the workflow reducer verbs, so the reducer stays the only lifecycle
authority; this module deliberately has no way to reach it.

"""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import subprocess
from typing import TYPE_CHECKING, Any, Callable, Mapping

from . import host_proof as host_proof_mod
from . import overseer as overseer_mod
from . import manifest as manifest_mod
from .failure_cause import (
    ENVIRONMENT_RECOVERY_CAUSES, classify_verification_failure,
)
from .git_inspection import GitInspectionError
from .graph import Node
from .mission import enforced_network_destinations, mission_authority_envelope
from .manifest import (
    ManifestError, enforce_artifact_policy,
    manifest_observation_payload,
)
from .runner import verify as verify_mod
from .runner.fly_verify import CheckCellError, verification_runner
from .runner.remote import RemoteError
from .test_impact import execute_impacted_verification
from .verification_preflight import (
    DOC_CLAIM_INSPECTION_FAILED, check_candidate_doc_claims, check_move_only_lane, format_findings,
)

if TYPE_CHECKING:
    from .storage.project_graph import ProjectGraph


#: Blocked reason when the verification runner itself (a Fly check cell)
#: cannot be provisioned, reached, or read. Named so the Build card and the
#: recovery projection show infrastructure, never a candidate defect.
VERIFICATION_UNAVAILABLE = "verification.check_cell_unavailable"

#: Typed-result vocabulary: every value ``verify``/``reverify`` can return.
FAST_PATH_ADMITTED = "fast_path_admitted"
NO_CHANGE_SETTLE = "no_change_settle"
MANIFEST_FAILED = "manifest_failed"
DOC_CLAIMS_FAILED = "doc_claims_failed"
MOVE_ONLY_FAILED = "move_only_failed"
SECURITY_BLOCKED = "security_blocked"
STRUCTURE_BUDGET_EXCEEDED = "structure_growth_budget_exceeded"
VERIFICATION_FAILED = "verification_failed"
HOST_PROOF_FAILED = "host_proof_failed"
AMENDMENT_REQUIRED = "amendment_required"
CANDIDATE_CHANGED = "candidate_changed"
PASSED = "passed"

#: Admission vocabulary for :class:`CandidateAdmission.kind`.
ADMITTED = "admitted"
BLOCKED = "blocked"


@dataclass(frozen=True)
class Disposition:
    """One reducer-bound routing decision for the consumer to apply.

    Carries the target state, trigger, blocked reason, and actor for the
    workflow reducer; whether a choices audit must run before the routing;
    and — when the route is the executor fix path — the fail-or-fix
    ``cause`` and ``failure_evidence``. A non-``None`` ``cause`` means the
    consumer routes through its fail-or-fix policy, which itself chooses
    between the fix path and FAILED; ``target_state`` is then unset.
    """

    trigger: str
    target_state: str | None = None
    blocked: str | None = None
    actor: str = "agentos"
    audit_first: bool = False
    cause: str | None = None
    failure_evidence: str | None = None


@dataclass(frozen=True)
class SizeAdvisory:
    """A sub-2x envelope overage the consumer must record as advisory."""

    envelope: overseer_mod.EnvelopeAssessment
    stats: Mapping[str, Any]


@dataclass(frozen=True)
class CandidateAdmission:
    """Typed result of one admission (or re-admission) observation."""

    kind: str
    fast_path: bool
    head: str
    stats: Mapping[str, Any]
    advisory: SizeAdvisory | None = None
    disposition: Disposition | None = None
    #: How the consumer enters verification: an operator amendment answer or
    #: a pipeline resume arrives as a command trigger, everything else as an
    #: observation. The consumer maps the trigger onto the reducer verb.
    enter_verifying: Disposition | None = None


@dataclass(frozen=True)
class VerificationOutcome:
    """Typed result of one verification (or re-verification) stage."""

    kind: str
    disposition: Disposition | None = None
    settle_reason: str | None = None
    head: str | None = None
    stats: Mapping[str, Any] | None = None
    changed_manifest: Any | None = None
    manifest_payload: Mapping[str, Any] | None = None
    observations: tuple = ()
    network_assessment: Any | None = None


class CandidatePipeline:
    """Drives one completed candidate from admission through verification.

    Construct one instance per completed run, then call ``admit``,
    ``verify``, ``readmit``, ``normalize``, and ``reverify`` in that order,
    applying each returned typed result before the next call. The instance
    keeps the working state (head, stats, manifest, observations) between
    stages; every returned result is frozen.
    """

    def __init__(
        self, *, graph: ProjectGraph, run: Node, allocation: Any, manager: Any,
        payload: dict, amendment: dict | None, verify_trigger: str,
        verify_actor: str,
        event: Callable[..., Any],
        lane: Mapping[str, Any],
        checkpoint_threshold_stats: Callable[[dict], dict],
        evidence_payload: Callable[..., dict],
        evidence_meta: Mapping[str, str],
        record_inspection_failure: Callable[..., Any],
        persist_verification_receipts: Callable[..., Any] | None,
        no_changes_sentinel: Callable[[], str | None],
        protected_verifier: Callable[..., Any] | None = None,
        structure_budget_measurer: Callable[..., dict] | None = None,
        verification_operation_factory: Callable[[], Any] | None = None,
        host_proof_runner: Callable[..., dict] | None = None,
    ) -> None:
        self._graph = graph
        self._run = run
        self._allocation = allocation
        self._manager = manager
        self._payload = payload
        self._amendment = amendment
        self._verify_trigger = verify_trigger
        self._verify_actor = verify_actor
        self._event = event
        self._lane = lane
        self._checkpoint_threshold_stats = checkpoint_threshold_stats
        self._evidence_payload = evidence_payload
        self._evidence_meta = dict(evidence_meta)
        self._record_inspection_failure = record_inspection_failure
        self._persist_verification_receipts = persist_verification_receipts
        self._no_changes_sentinel = no_changes_sentinel
        self._protected_verifier = protected_verifier
        self._structure_budget_measurer = structure_budget_measurer
        self._verification_operation_factory = verification_operation_factory
        self._host_proof_runner = host_proof_runner
        self._protected_summary = None
        self._host_proofs: dict | None = None
        # Working state threaded between stages.
        self._fast_path = False
        self._head = ""
        self._stats: dict = {}
        self._changed_manifest: Any | None = None
        self._manifest_payload: dict | None = None
        self._observations: list = []
        self._runner: Any | None = None
        self._destinations: Any | None = None

    @property
    def protected_summary(self):
        return self._protected_summary

    # -- admission -----------------------------------------------------------

    def admit(self) -> CandidateAdmission:
        """Resolve the lane and assess the completed candidate's envelope."""
        lane = self._lane
        self._fast_path = lane["workflow_mode"] == "fast" and not self._payload.get('protected_acceptance')
        self._head = self._manager.observe_head(self._allocation)
        self._stats = self._manager.observe_candidate_stats(self._allocation)
        advisory = None
        if not self._fast_path:
            threshold_stats = self._checkpoint_threshold_stats(self._stats)
            live = overseer_mod.check_live(
                mission=self._payload, stats=threshold_stats)
            envelope = overseer_mod.assess_envelope(
                mission=self._payload, stats=threshold_stats)
            if live.hard_violation:
                self._event(self._run.id, "overseer.hard_violation", {
                    "reasons": live.reasons, "completed": True})
                return CandidateAdmission(
                    kind=BLOCKED, fast_path=self._fast_path, head=self._head,
                    stats=self._stats,
                    disposition=Disposition(
                        target_state="RECOVERY_REQUIRED",
                        trigger="hard_violation",
                        blocked="completed work violates hard bounds: "
                        + ";".join(live.reasons)[:300]))
            if envelope.band == "advisory":
                advisory = SizeAdvisory(
                    envelope=envelope, stats=threshold_stats)
        # Entering verification is an observation when the pipeline reached
        # it on its own, and a command when an operator's amendment answer or
        # pipeline resume put it here; the consumer maps the trigger onto the
        # matching reducer verb.
        return CandidateAdmission(
            kind=ADMITTED, fast_path=self._fast_path, head=self._head,
            stats=self._stats, advisory=advisory,
            enter_verifying=Disposition(
                target_state="VERIFYING", trigger=self._verify_trigger,
                actor=self._verify_actor))

    # -- verification --------------------------------------------------------

    def verify(self) -> VerificationOutcome:
        """Commit, bind, and verify the candidate; return the typed outcome."""
        if self._manager.is_dirty(self._allocation):
            # Sandboxed executors can't reach the shared git object store, and
            # operator repairs arrive uncommitted — EVERYTHING that will be
            # verified must be committed, so verification, review, and
            # delivery all see the exact same head. Bounds-checked first.
            self._head = self._commit_all()
        if self._head == self._allocation.base_commit and not self._payload.get('protected_acceptance'):
            reason = (
                self._no_changes_sentinel()
                or "executor completed successfully with no candidate changes"
            )
            return VerificationOutcome(
                kind=NO_CHANGE_SETTLE, settle_reason=reason, head=self._head,
                stats=self._stats)
        outcome = self._bind_manifest(enforce=not self._fast_path)
        if outcome is not None:
            return outcome
        self._event(
            self._run.id,
            "manifest.observed",
            manifest_observation_payload(self._changed_manifest, self._stats),
        )
        budget_outcome = self._structure_budget_outcome()
        if budget_outcome is not None:
            return budget_outcome
        if self._fast_path:
            return self._admit_fast_path()
        manifest_payload = self._manifest_payload
        assert manifest_payload is not None
        markdown_changed = any(
            str(entry.get("new_path") or entry.get("old_path") or "")
            .startswith("docs/")
            and str(entry.get("new_path") or entry.get("old_path") or "")
            .endswith(".md")
            for entry in manifest_payload.get("entries", []))
        claim_findings = (check_candidate_doc_claims(
            self._allocation.worktree_path,
            self._changed_manifest.base_commit,
            self._changed_manifest.head_commit) if markdown_changed else [])
        # Only a candidate that could not be read blocks. A claim word with no
        # citation is recorded as a note: the word list ("delivered",
        # "renders", "implemented") failed six finished Builds in twelve days
        # on ordinary sentences in reference docs (2026-11-12).
        unread = any(item.get("code") == DOC_CLAIM_INSPECTION_FAILED for item in claim_findings)
        if claim_findings:
            self._event(self._run.id, "verification.claims_failed" if unread else "verification.claims_flagged", {
                "findings": claim_findings,
                "base_commit": self._changed_manifest.base_commit,
                "head_commit": self._changed_manifest.head_commit,
            })
        if unread:
            return self._fix_outcome(
                DOC_CLAIMS_FAILED,
                blocked="documentation claim verification failed",
                failure_evidence=format_findings(claim_findings))
        # Ship-mirror time: the completed candidate now exists, so the full
        # move_proof verdict applies, not just the base-tree subset preflight
        # could check before the mission ran. A non-move spec is untouched.
        move_only_findings = check_move_only_lane(
            self._payload,
            repo_root=str((self._payload.get("repository") or {})
                          .get("root") or "") or None,
            candidate_root=self._allocation.worktree_path,
        )
        if move_only_findings:
            self._event(self._run.id, "verification.move_proof_failed", {
                "findings": move_only_findings,
                "base_commit": self._changed_manifest.base_commit,
                "head_commit": self._changed_manifest.head_commit,
            })
            return self._fix_outcome(
                MOVE_ONLY_FAILED,
                blocked="move-only verification failed",
                failure_evidence=format_findings(move_only_findings))
        # Roadmap E03: an open critical or high finding blocks this exact head.
        from .security_findings import failure_text, scan_candidate
        security = scan_candidate(
            self._allocation.worktree_path, self._changed_manifest.base_commit,
            self._changed_manifest.head_commit)
        self._event(self._run.id, "verification.security_scanned", security)
        if security["blocked"]:
            return self._fix_outcome(
                SECURITY_BLOCKED, blocked="security findings block this candidate",
                failure_evidence=failure_text(security))
        self._destinations = enforced_network_destinations(self._payload)
        try:
            all_ok = self._contained_verification()
        except (CheckCellError, RemoteError) as exc:
            return self._verification_unavailable_outcome(exc)
        denied_destination = next((
            (observation.get("containment") or {}).get(
                "network_denied_destination")
            for observation in self._observations
            if (observation.get("containment") or {}).get(
                "network_denied_destination")), None)
        network_assessment = overseer_mod.assess_network_envelope(
            mission=self._payload, denied_destination=denied_destination)
        amendment_required = (network_assessment.band == "amendment"
                              and self._amendment is None)
        if all_ok and not amendment_required:
            self._run_host_proofs()
        failure_cause = self._record_impacted_verification(
            passed=all_ok and not self._host_proof_failed(),
            authority_envelope=mission_authority_envelope(self._payload),
            criteria_coverage=self._payload.get("criteria_coverage"),
        )
        if amendment_required:
            return VerificationOutcome(
                kind=AMENDMENT_REQUIRED, head=self._head, stats=self._stats,
                changed_manifest=self._changed_manifest,
                manifest_payload=self._manifest_payload,
                observations=tuple(self._observations),
                network_assessment=network_assessment)
        if not all_ok:
            return self._failed_verification_outcome(failure_cause)
        if self._host_proof_failed():
            return self._host_proof_failed_outcome()
        if self._amendment is not None:
            # The approval binds the clean, committed candidate recorded in
            # the Decision.  Verification-side or operator dirt after resume
            # is not part of that authority and must not be reviewed using
            # the pre-verification manifest (or delivered as its older head).
            current_head = self._manager.observe_head(self._allocation)
            current_stats = self._manager.observe_candidate_stats(self._allocation)
            if (self._manager.is_dirty(self._allocation)
                    or current_head != self._amendment.get("head_commit")
                    or current_stats != self._amendment.get("stats")):
                self._event(self._run.id, "amendment.worktree_changed", {
                    "stage": "post_verification", "head": current_head,
                    "stats": current_stats,
                })
                return VerificationOutcome(
                    kind=CANDIDATE_CHANGED, head=current_head,
                    stats=current_stats,
                    changed_manifest=self._changed_manifest,
                    manifest_payload=self._manifest_payload,
                    observations=tuple(self._observations),
                    disposition=Disposition(
                        target_state="RECOVERY_REQUIRED",
                        trigger="candidate_changed",
                        blocked="amendment candidate changed during "
                                "verification"))
        return self._passed()

    def readmit(self) -> CandidateAdmission:
        """Re-apply mechanical routing at final review admission.

        Verification can change the worktree (or an operator can touch it)
        after the completed-candidate check: these findings are authority
        decisions, never executor-review failures.
        """
        self._stats = self._manager.observe_candidate_stats(self._allocation)
        return self._mechanical_readmission(stage="review_admission")

    def normalize(self) -> CandidateAdmission:
        """Bind successful verification side effects to a clean head.

        Runs only when no amendment resume is in flight: side effects are
        candidate content, so commit them, then reassess the complete
        committed diff before deciding whether to review or stop.
        """
        if self._manager.is_dirty(self._allocation):
            self._head = self._commit_all()
        else:
            self._head = self._manager.observe_head(self._allocation)
        self._stats = self._manager.observe_candidate_stats(self._allocation)
        return self._mechanical_readmission(
            stage="review_admission_post_commit")

    def reverify(self) -> VerificationOutcome:
        """Re-manifest and re-verify when normalization moved the head, or
        when the required host proofs have not run on this clean head."""
        if (self._head == self._changed_manifest.head_commit
                and not self._host_proofs_pending()):
            return self._passed()
        outcome = self._bind_manifest(enforce=True)
        if outcome is not None:
            return outcome
        self._event(
            self._run.id,
            "manifest.observed",
            manifest_observation_payload(
                self._changed_manifest, self._stats,
                stage="post_verification"),
        )
        budget_outcome = self._structure_budget_outcome()
        if budget_outcome is not None:
            return budget_outcome
        try:
            all_ok = self._contained_verification()
        except (CheckCellError, RemoteError) as exc:
            return self._verification_unavailable_outcome(exc)
        if all_ok:
            self._run_host_proofs()
        failure_cause = self._record_impacted_verification(
            passed=all_ok and not self._host_proof_failed(),
            criteria_coverage=self._payload.get("criteria_coverage"),
        )
        if not all_ok:
            return self._failed_verification_outcome(failure_cause)
        if self._host_proof_failed():
            return self._host_proof_failed_outcome()
        if (self._manager.is_dirty(self._allocation)
                or self._manager.observe_head(self._allocation) != self._head):
            self._event(self._run.id, "verification.worktree_changed", {
                "stage": "post_normalization_recheck"})
            return VerificationOutcome(
                kind=CANDIDATE_CHANGED, head=self._head, stats=self._stats,
                changed_manifest=self._changed_manifest,
                manifest_payload=self._manifest_payload,
                observations=tuple(self._observations),
                disposition=Disposition(
                    target_state="RECOVERY_REQUIRED",
                    trigger="candidate_changed",
                    blocked="verification changed normalized candidate"))
        return self._passed()

    # -- shared stage mechanics ----------------------------------------------

    def _commit_all(self) -> str:
        head = self._manager.commit_all(
            self._allocation,
            message="agentos: "
            f"{str(self._payload.get('goal', 'mission'))[:80]}",
        )
        self._event(self._run.id, "harness.committed", {"head": head})
        return head

    def _bind_manifest(self, *, enforce: bool) -> VerificationOutcome | None:
        """Generate and store the changed manifest, or a failure outcome.

        An uncovered binary or large generated artifact cannot be reviewed at
        all, so it stops here — before any verification command runs and long
        before a reviewer is asked to judge it.
        """
        try:
            changed_manifest = manifest_mod.generate_manifest(
                self._allocation.worktree_path, self._allocation.base_commit,
                self._head,
            )
            if enforce:
                enforce_artifact_policy(changed_manifest)
        except ManifestError as exc:
            self._event(
                self._run.id, "manifest.failed", {"error": str(exc)[:400]})
            self._record_inspection_failure(
                self._run.id, exc, stage="manifest_generation")
            return VerificationOutcome(
                kind=MANIFEST_FAILED, head=self._head, stats=self._stats,
                disposition=Disposition(
                    target_state="FAILED", trigger="verify_infra_fail",
                    blocked=exc.blocking_reason(
                        "changed-file manifest failed")))
        self._changed_manifest = changed_manifest
        self._manifest_payload = changed_manifest.to_dict()
        return None

    def _admit_fast_path(self) -> VerificationOutcome:
        """Record the owner-selected verification/review skip as Evidence."""
        evidence = self._graph.put_node(
            "Evidence",
            self._evidence_payload(
                base_commit=self._changed_manifest.base_commit,
                head_commit=self._changed_manifest.head_commit,
                manifest_digest=self._changed_manifest.digest,
                manifest_payload=self._manifest_payload,
                manifest_summary=self._changed_manifest.summary,
                observations=[],
                passed=True,
                skipped={
                    "verification": True,
                    "review": True,
                    "reason": "workflow.mode=fast",
                    # Not run and not passed: landing still requires them.
                    **({"host_proofs": "deferred_to_landing"}
                       if host_proof_mod.required(self._payload) else {}),
                },
                authority_envelope=mission_authority_envelope(
                    self._payload),
            ),
            self._evidence_meta,
        )
        self._graph.put_edge(self._run.id, evidence.id, "produced")
        self._event(self._run.id, "workflow.fast_path", {
            "verification": "skipped",
            "review": "skipped",
            "envelope": "skipped",
            "head_commit": self._changed_manifest.head_commit,
            "manifest_digest": self._changed_manifest.digest,
        })
        return VerificationOutcome(
            kind=FAST_PATH_ADMITTED, head=self._changed_manifest.head_commit,
            stats=self._stats, changed_manifest=self._changed_manifest,
            manifest_payload=self._manifest_payload,
            disposition=Disposition(
                target_state="REVIEWING", trigger="review_begin",
                audit_first=True))

    def _run_impacted_verification(self) -> bool:
        """Execute impacted verification and emit its selection event."""
        self._verification = execute_impacted_verification(
            self._runner, repository=self._allocation.worktree_path,
            changed_manifest=self._changed_manifest,
            manifest_payload=self._manifest_payload, payload=self._payload,
            destinations=self._destinations,
        )
        self._event(self._run.id, self._verification.event_kind, {
            **self._verification.event, "recomputed": True,
            "verify_trigger": self._verify_trigger,
            # The merge gate reuses this verdict only for this exact head and base.
            "head_commit": self._changed_manifest.head_commit,
            "base_commit": self._changed_manifest.base_commit,
        })
        self._observations = self._verification.observations
        if self._payload.get('protected_acceptance'):
            if self._protected_verifier is None:
                self._protected_summary=dict(status='unavailable',passed=False,error='protected_acceptance.runner_unavailable')
            else:
                extra,self._protected_summary=self._protected_verifier(self._runner,
                    cwd=self._allocation.worktree_path,manifest=self._manifest_payload,
                    manifest_digest=self._changed_manifest.digest)
                self._observations=list(self._observations)+extra
            self._event(self._run.id,'verification.protected_acceptance',self._protected_summary)
        return self._verification.ok and (self._protected_summary is None or self._protected_summary['passed'])

    def _record_impacted_verification(self, *, passed: bool, **extra) -> str | None:
        """Record Evidence; return the typed cause of a failed command run."""
        failure_cause = (
            None if passed else classify_verification_failure(self._observations)
        )
        if failure_cause is not None:
            extra["failure_cause"] = failure_cause
        self._record_verification_evidence(passed=passed, **extra)
        return failure_cause

    def _record_verification_evidence(self, *, passed: bool, **extra) -> None:
        """Append the run-linked Evidence node and verification receipts."""
        if self._protected_summary is not None:extra['protected_acceptance']=self._protected_summary
        host = self._current_host_proofs()
        if host is not None:
            # The landing host-proof contract, bound to this exact head.
            protected = extra.get('protected_acceptance') or {
                'passed': host['passed'], 'status': host['status']}
            extra['protected_acceptance'] = {**protected, 'host_proofs': host}
        evidence = self._graph.put_node(
            "Evidence",
            self._evidence_payload(
                base_commit=self._changed_manifest.base_commit,
                head_commit=self._changed_manifest.head_commit,
                manifest_digest=self._changed_manifest.digest,
                manifest_payload=self._manifest_payload,
                manifest_summary=self._changed_manifest.summary,
                observations=self._observations,
                passed=passed,
                **extra,
            ),
            self._evidence_meta,
        )
        self._graph.put_edge(self._run.id, evidence.id, "produced")
        if self._persist_verification_receipts is not None:
            self._persist_verification_receipts(
                self._evidence_meta["mission"], self._run, self._observations)

    def _mechanical_readmission(self, *, stage: str) -> CandidateAdmission:
        """One live/envelope re-check over the freshly observed candidate."""
        live = overseer_mod.check_live(
            mission=self._payload, stats=self._stats)
        envelope = overseer_mod.assess_envelope(
            mission=self._payload, stats=self._stats)
        if live.hard_violation:
            self._event(self._run.id, "overseer.hard_violation", {
                "reasons": live.reasons, "completed": True, "stage": stage})
            return CandidateAdmission(
                kind=BLOCKED, fast_path=self._fast_path, head=self._head,
                stats=self._stats,
                disposition=Disposition(
                    target_state="RECOVERY_REQUIRED",
                    trigger="hard_violation", audit_first=True,
                    blocked="completed work violates hard bounds: "
                    + ";".join(live.reasons)[:300]))
        advisory = (SizeAdvisory(envelope=envelope, stats=self._stats)
                    if envelope.band == "advisory" else None)
        return CandidateAdmission(
            kind=ADMITTED, fast_path=self._fast_path, head=self._head,
            stats=self._stats, advisory=advisory)

    def _contained_verification(self) -> bool:
        """Run impacted verification on this host's runner (local boundary or
        a Fly check cell); the cell is destroyed as soon as its commands end."""
        self._runner = verification_runner(
            output_root=Path(str(self._run.payload["run_dir"])) / "verification",
            worktree=self._allocation.worktree_path,
            repository_root=getattr(self._allocation, "repository_root", None),
            operation_factory=self._verification_operation_factory,
        )
        completed = False
        try:
            result = self._run_impacted_verification()
            completed = True
            return result
        finally:
            close = getattr(self._runner, "close", None)
            if close is not None:
                close(completed=completed)

    def _verification_unavailable_outcome(self, exc: Exception) -> VerificationOutcome:
        """A check cell that cannot be provisioned, reached, or read is
        verification infrastructure unavailable: a named block, never a
        pass and never a silent retry on the next poll."""
        code = str(getattr(exc, "code", None) or exc)[:200]
        blocked = f"{VERIFICATION_UNAVAILABLE}: {code}"
        self._event(self._run.id, "verification.infrastructure_unavailable", {
            "reason": VERIFICATION_UNAVAILABLE, "error": str(exc)[:400],
            "head_commit": self._head})
        return self._recovery_outcome(blocked)

    def _recovery_outcome(self, blocked: str) -> VerificationOutcome:
        """Infrastructure, not the candidate, failed: park in RECOVERY_REQUIRED
        with the named reason, outside the executor fix budget."""
        return VerificationOutcome(
            kind=VERIFICATION_FAILED, head=self._head, stats=self._stats,
            changed_manifest=self._changed_manifest,
            manifest_payload=self._manifest_payload,
            observations=tuple(self._observations),
            disposition=Disposition(
                target_state="RECOVERY_REQUIRED", trigger="inspection_failed",
                blocked=blocked))

    def _failed_verification_outcome(
        self, failure_cause: str | None,
    ) -> VerificationOutcome:
        """Route a contained-command failure by its typed cause."""
        if self._protected_summary is not None and not self._protected_summary['passed']:
            if self._protected_summary['status']=='unavailable':
                return VerificationOutcome(kind=VERIFICATION_FAILED,head=self._head,
                    observations=tuple(self._observations),disposition=Disposition(
                        target_state='RECOVERY_REQUIRED',trigger='inspection_failed',
                        blocked='protected_acceptance.unavailable'))
            import json
            return self._fix_outcome(VERIFICATION_FAILED,blocked='protected acceptance failed',
                failure_evidence=json.dumps(self._protected_summary))
        cause = failure_cause or classify_verification_failure(
            self._observations)
        if cause in ENVIRONMENT_RECOVERY_CAUSES:
            return self._recovery_outcome(cause)
        detail = self._verification.blocked
        blocked = (
            cause if not detail or detail == "verification failed"
            else f"{cause}: {detail}"
        )
        return self._fix_outcome(
            VERIFICATION_FAILED, blocked=blocked,
            failure_evidence=self._verification.failure_evidence)

    def _run_host_proofs(self) -> None:
        """Run the required host proofs this host can run, once contained
        checks pass, on the clean verified head; defer the rest to landing.

        A dirty worktree is verification side effects that normalization
        commits, so the proofs run again on that head in ``reverify``.
        """
        head = self._changed_manifest.head_commit
        self._host_proofs = host_proof_mod.candidate_proofs(
            self._evidence_meta.get("mission"), self._payload, self._run.id,
            self._allocation.worktree_path, head,
            clean=lambda: (not self._manager.is_dirty(self._allocation)
                           and self._manager.observe_head(self._allocation) == head),
            runner=self._host_proof_runner)
        if self._host_proofs is not None:
            self._event(self._run.id, "verification.host_proofs", {
                key: self._host_proofs.get(key) for key in (
                    "status", "checked_head", "candidate_unchanged", "reason")} | {
                "results": [{key: row.get(key) for key in (
                    "criterion", "command", "passed", "deferred", "reason",
                    "exit_code", "tests_run", "deferred_checks")}
                    for row in self._host_proofs["results"]]})

    def _current_host_proofs(self) -> dict | None:
        """The host proof summary bound to the currently verified head."""
        host = self._host_proofs
        if (host is None or self._changed_manifest is None
                or host.get("checked_head") != self._changed_manifest.head_commit):
            return None
        return host

    def _host_proof_failed(self) -> bool:
        host = self._current_host_proofs()
        return host is not None and host["status"] == "failed"

    def _host_proofs_pending(self) -> bool:
        """Required proofs never ran on this head: the worktree was not clean."""
        host = self._host_proofs
        return host is not None and (
            host.get("checked_head") != self._head
            or host.get("reason") == host_proof_mod.CANDIDATE_NOT_CLEAN)

    def _host_proof_failed_outcome(self) -> VerificationOutcome:
        """A failed required host proof stops the Build before review or PR
        admission, with its command, output and the corrective step."""
        host = self._host_proofs
        commands = "; ".join(
            " ".join(map(str, row.get("command") or ()))
            for row in host["results"]
            if row.get("passed") is not True and not row.get("deferred"))
        return self._fix_outcome(
            HOST_PROOF_FAILED,
            blocked=f"host_proof_failed: {commands or host.get('reason')}"[:400],
            failure_evidence=host_proof_mod.failure_text(host))

    def _structure_budget_outcome(self) -> VerificationOutcome | None:
        """Fail an approved structure growth budget overrun before review.

        Delivery stays the authority. This runs the same measurement against
        the approved base so the overrun stops the run with exact numbers
        before a reviewer is asked, instead of after review passes.
        """
        budget = self._payload.get("structure_growth_budget")
        if budget is None or self._structure_budget_measurer is None:
            return None
        from .mission_contract import mission_contract
        base = (mission_contract(self._payload).repository.base_commit
                or str(self._allocation.base_commit))
        try:
            result = self._structure_budget_measurer(
                self._allocation.worktree_path, budget, base=base,
                candidate=self._head)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            # Unmeasurable here is not a verdict; delivery measures again.
            self._event(self._run.id, "verification.structure_budget_unmeasured",
                        {"error": str(exc)[:400], "head_commit": self._head})
            return None
        self._event(self._run.id, "verification.structure_budget", {
            **result, "base_commit": base, "head_commit": self._head})
        if not result["excess"]:
            return None
        overruns = "; ".join(
            f"{item['subject']} {item['measure']} grew "
            f"+{item['observed_delta']} against an approved "
            f"+{item['approved_delta']}" for item in result["excess"])
        return self._fix_outcome(
            STRUCTURE_BUDGET_EXCEEDED,
            blocked=f"structure_growth_budget_exceeded: {overruns}"[:400],
            failure_evidence=(
                f"Structure growth budget exceeded: {overruns}. Delivery "
                "refuses this candidate. Reduce the growth so each measure "
                "stays within its approved delta; do not edit the ratchet "
                "baselines or ledger.\n" + json.dumps(
                    {**result, "base_commit": base,
                     "head_commit": self._head}, sort_keys=True)))

    def _fix_outcome(
        self, kind: str, *, blocked: str, failure_evidence: str,
    ) -> VerificationOutcome:
        """A verification finding the consumer routes through fail-or-fix."""
        return VerificationOutcome(
            kind=kind, head=self._head, stats=self._stats,
            changed_manifest=self._changed_manifest,
            manifest_payload=self._manifest_payload,
            observations=tuple(self._observations),
            disposition=Disposition(
                trigger="verification_failed", audit_first=True,
                cause="verification_failed", blocked=blocked,
                failure_evidence=failure_evidence))

    def _passed(self) -> VerificationOutcome:
        return VerificationOutcome(
            kind=PASSED, head=self._head, stats=self._stats,
            changed_manifest=self._changed_manifest,
            manifest_payload=self._manifest_payload,
            observations=tuple(self._observations))
