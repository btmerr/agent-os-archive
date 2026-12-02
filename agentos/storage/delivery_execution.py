"""One fenced owner-requested merge or grant-covered prospective-main delivery."""

import contextlib
from dataclasses import dataclass, replace
from pathlib import Path
import re
import sys
import time

from agentos.deploy import (DeployConfig, Deployer, MERGE_GATE_LOCK_WAIT_SECONDS, gate_newest_main, merge_handoff,
                           prospective_merge_authority)
from agentos.graph import Node
from agentos.runner.deliver import PullRequestRecord, PullRequestOutcome, DeliveryPreflightRefused, brokered_push_gated_main
from agentos.runner.worktrees import WorktreeAllocation
from . import delivery_attempts as attempts
from .database import StorageError
from .delivery_decisions import mission_row
from .delivery_recovery_cards import answers, bound_card, latest, reviewed
from .delivery_repository import catalog_fields, observed_fields
from .delivery_settlement import binding, record_completion
from . import delivery_call
from .worker_lease import WorkerLease, commit_order_lock_wait

#: A merge waits this long for a core release that is handing off.
MERGE_HANDOFF_WAIT_SECONDS = MERGE_GATE_LOCK_WAIT_SECONDS

LEASE_SECONDS = 300


@dataclass(frozen=True)
class Delivery:
    mission: Node
    run: Node
    pr: Node
    record: PullRequestRecord
    allocation: WorktreeAllocation
    goal_delegation: dict | None = None
    retry_gate_id: str | None = None
    #: The PullRequest head_commit the review approved. ``record.head_commit``
    #: differs only after a recorded baselines conflict resolution.
    reviewed_head: str | None = None


def reviewed_head(delivery):
    return getattr(delivery, "reviewed_head", None) or delivery.record.head_commit


def reviewed_record(delivery):
    """The record bound to the reviewed head, for every settlement and blockage write."""
    head = reviewed_head(delivery)
    return delivery.record if delivery.record.head_commit == head else replace(delivery.record, head_commit=head)


def require_maintenance(service, delivery, *, gate=None):
    from .landing_jobs import require_effect
    from agentos.brain_delegation import DelegationError
    from agentos.brain_maintenance import require
    from agentos.errors import ServiceError
    try:
        require_effect(service, delivery)
        if delivery.goal_delegation is not None:
            require(service, delivery.goal_delegation, mission_id=delivery.mission.id, action='land')
    except (DelegationError, StorageError, ServiceError) as error:
        if gate is None:
            raise
        from agentos.runner.deliver import DeliveryError
        raise DeliveryPreflightRefused(DeliveryError(str(getattr(error, 'code', error))), record=delivery.record,
            prospective=gate.payload['prospective'], expected_base=gate.payload['base']) from error


class GateBlocked(Exception):
    def __init__(self, result):
        self.result = result


def prepare(service, decision, mission_id, *, mode="merge"):
    graph = service.graph
    with graph.transaction() as tx:
        card = tx.require(decision.id)
        if card.digest != decision.digest:
            raise StorageError("storage.delivery_decision_binding_mismatch")
        mission, run, pr = binding(tx, str(card.payload.get("run_id") or ""))
        row = mission_row(tx, mission_id, run.id)
        if mission.id != mission_id or row["state"] != "DRAFT_READY":
            raise StorageError("storage.delivery_state_changed")
        bound_card(tx, card, mission_id, run, pr)
        reviewed(tx, run, pr.payload["head_commit"])
        if answers(tx, card) or latest(tx, card.payload["delivery_episode"]).id != card.id:
            raise StorageError("storage.delivery_decision_already_answered")
        if card.payload["delivery_mode"] != mode or "repository" not in mission.payload:
            raise StorageError("storage.native_delivery_execution_unavailable")
        repository = mission.payload["repository"]
        if not isinstance(repository, dict) or not repository.get("root") or repository.get("slug") != pr.payload["repository"]:
            raise StorageError("storage.delivery_repository_binding_required")
        catalog_fields(tx, pr)
        allocation = WorktreeAllocation.from_dict(dict(run.payload["allocation"]))
        if Path(allocation.repository_root).resolve() != Path(repository["root"]).resolve():
            raise StorageError("storage.delivery_repository_binding_mismatch")
        if tx.conn.execute("SELECT 1 FROM checkouts WHERE workspace_id=%s AND project_id=%s AND host_id=%s AND root=%s",
            (graph.scope.workspace, graph.project, service.registry.host, allocation.repository_root)).fetchone() is None:
            raise StorageError("storage.delivery_checkout_binding_required")
        # A baselines conflict resolution Agent OS pushed onto this reviewed
        # head re-points the PR; the observation, merge inputs and gate follow
        # the pushed head while the review stays bound to the reviewed one.
        head = (attempts.reconciled_head(tx, run, pr) if mode == "merge" else None) or pr.payload["head_commit"]
        record = PullRequestRecord(number=pr.payload["number"], url=pr.payload["url"], repository=pr.payload["repository"],
            base_branch="main", head_branch=pr.payload["head_branch"], head_commit=head, is_draft=True)
        from .delivery_recovery_cards import retry_gate
        return Delivery(mission, run, pr, record, allocation,
                        retry_gate_id=retry_gate(tx, mission_id, card, pr), reviewed_head=pr.payload["head_commit"])


def composition_inputs(service, delivery, remote):
    inputs = remote.resolve_merge_inputs(delivery.record)
    prior = service._prior_blocked_composition(delivery.run, delivery.pr, inputs)
    if prior is not None and prior.id != delivery.retry_gate_id:
        return inputs, (prior, {"merged": False, "reason": "composition_gate_already_blocked",
                               "blocker": "composition_gate", "evidence": dict(prior.payload)})
    return inputs, None


def compose(service, delivery, remote, approver):
    """Compose the candidate onto main and gate that exact commit.

    The composition stays: its commit is the one pushed to main, its base
    binds the lease push, and the protected verifier runs on it. Its test
    run is no longer a second verification. It runs only what the passed
    verification did not prove or what main's move reaches
    (agentos.verdict_reuse), and nothing when the verdict is reused.
    """
    inputs, blocked = composition_inputs(service, delivery, remote)
    if blocked is not None:
        return blocked
    deployer = Deployer(DeployConfig(repo=Path(delivery.allocation.repository_root), python=Path(sys.executable),
                                    state_root=service.state_root, remote="origin", branch="main"))
    from agentos.protected_acceptance import composition_verifier
    from agentos.host_proof import gate_modules
    extra = gate_modules(delivery.mission.payload)
    options = {**service._mission_prospective_gate_kwargs(delivery.mission),
               **composition_verifier(service,delivery.mission,delivery.run,reviewed_head=reviewed_head(delivery))}
    from agentos.verdict_reuse import verified_facts
    # The passed verification of the reviewed head, which this gate reuses.
    facts = verified_facts(service.graph, delivery.run.id, reviewed_head(delivery))
    gate, proof, settled = gate_newest_main(remote, delivery.record, inputs,
        gate_once=lambda current: remote.prospective_deploy_gate(delivery.record,
            base=current["base"], candidate=current["candidate"],
            gate_candidate=lambda commit: deployer.evaluate_candidate_gate(
                commit, lock_wait_seconds=MERGE_GATE_LOCK_WAIT_SECONDS, scope_base=current["base"],
                verified={"candidate": current["candidate"], "facts": facts},
                **({"extra_modules": extra} if extra else {})), **options),
        prove=lambda gate, attempt: service._record_prospective_merge_gate(delivery.run, delivery.pr,
            {"effect": "prospective_merge_gate", "run": delivery.run.id, "url": delivery.record.url,
             "delegated_by": approver, "attempt": attempt, **gate}),
        settled=lambda: None if observe_open(service, delivery, remote, record_outcome=False) else {"reobserve": True})
    if settled is not None:
        return proof, settled
    if gate.get("disposition") != "green":
        service._bump_counter("prospective_merge_gate_not_green")
        from agentos.main_red import start_triage
        start_triage(service, gate, run_id=delivery.run.id, repository_root=delivery.allocation.repository_root)
        return proof, {"merged": False, "reason": gate.get("disposition"), "blocker": "composition_gate", "evidence": gate}
    if re.fullmatch(r"[0-9a-fA-F]{40}", str(gate.get("prospective") or "")) is None:
        raise StorageError("storage.delivery_gate_binding_mismatch")
    return proof, None


def observe_open(service, delivery, remote, *, record_outcome=True):
    observed = remote.observe_pull_request_completion(delivery.record)
    record = delivery.record
    if (observed.repository != record.repository or observed.number != record.number
            or observed.reviewed_head != record.head_commit or observed.head_commit != record.head_commit
            or observed.base_branch != record.base_branch):
        raise StorageError("storage.delivery_observation_binding_mismatch")
    if (observed.outcome == PullRequestOutcome.OPEN and observed.state == "OPEN"
            and not observed.closed_at and not observed.merged_at and observed.merge_commit is None):
        return True
    if (observed.outcome == PullRequestOutcome.CLOSED_UNMERGED and observed.state == "CLOSED"
            and observed.closed_at and not observed.merged_at and observed.merge_commit is None):
        if record_outcome:
            proof = service._record_closed_observation(delivery.run, delivery.pr, reviewed_record(delivery),
                                                       closed_at=observed.closed_at)
            service._finalize_closed_pull_request(delivery.mission.id, receipt=proof)
        return False
    if observed.outcome == PullRequestOutcome.MERGED and observed.state == "MERGED" and observed.merged_at:
        if record_outcome:
            proof = service._record_observed_merge(delivery.run, delivery.pr, reviewed_record(delivery),
                                                   observed.merge_commit)
            service._finalize_merged(delivery.mission.id, receipt=proof)
        return False
    raise StorageError("storage.delivery_observation_ambiguous")


def compose_renewing(service, delivery, remote, approver, holder, *, composer=None):
    renewed = [time.monotonic()]

    def pulse():
        # One commit-order lock wait used to end renewal for good: the lease
        # expired mid-gate and the finished gate could only record an
        # unsettled outcome (12 Builds, 2026-10-25 to 2026-11-14). Like
        # planning, retry it on the next pulse within half the lease; held()
        # still checks the claim and its expiry on every renewal.
        try:
            holder[0] = delivery_call.renew(service.graph, holder[0], lease_seconds=LEASE_SECONDS)
            renewed[0] = time.monotonic()
        except Exception as exc:
            if not commit_order_lock_wait(exc) or time.monotonic() - renewed[0] >= LEASE_SECONDS / 2:
                raise
    lease = WorkerLease(pulse=pulse, seconds=LEASE_SECONDS, name=f"delivery-lease-{delivery.run.id}",
                        stop_error="storage.delivery_lease_worker_not_stopped")
    try:
        lease.pulse()
        lease.start()
        return (composer or compose)(service, delivery, remote, approver)
    finally:
        lease.stop()
        lease.check()


def failure_reason(exc):
    return getattr(exc, "code", str(exc) if isinstance(exc, StorageError) else type(exc).__name__)


def block(service, delivery, claim, result, approver, *, issued):
    if issued:
        result = {**result, "reason": "delivery_outcome_unsettled"}
    if not issued:
        try:
            attempts.abort_unissued(service.graph, claim)
        except StorageError:
            # A lost commit response, expired lease or fence can leave an
            # outstanding claim. Never clear it or retry the provider here.
            # The attempt record still settles a claim that never issued.
            try:
                settled = attempts.ended_unissued(service.graph, claim)
            except Exception:
                settled = False
            if not settled:
                result = {**result, "reason": "delivery_outcome_unsettled"}
    if result.get("reason") == "delivery_outcome_unsettled":
        service._set_blocked(delivery.mission.id,
                             "Delivery outcome is not confirmed. Agent OS will not repeat the request.")
    service._record_merge_blockage(delivery.mission.id, delivery.run, delivery.pr, reviewed_record(delivery),
                                  result, approver, create_receipt=False)
    return True


def acquire_repository_lock(service, repository, *, approver, wait=False, on_busy=None):
    """Return the acquired delivery lock, or report contention without consuming an Answer."""
    lock = service._repo_merge_lock(repository)
    # The ceremony answers from its own background thread (one per delivery
    # episode), so it waits for the lock: without the wait it lost every race
    # to the next delivery's merge and answered nothing (2026-11-02: two clean
    # PRs waited 2.5 h while merges ran back to back).
    if lock.acquire(blocking=wait or approver == getattr(service, "CEREMONY_AUTO_ANSWER_ACTOR", None)):
        return lock
    if on_busy is not None:
        on_busy()
    return None


def resume(service, decision, mission_id, *, approver, wait=False, automatic=False, goal_delegation=None,
           on_busy=None):
    """Return whether the owner Answer was consumed; lock contention consumes none
    and calls ``on_busy`` once, when given."""
    if decision.payload.get("delivery_mode") == "recover":
        from agentos.delivery import resume_recovery
        return resume_recovery(service, decision, mission_id, approver=approver, wait=wait,
                               automatic=automatic, goal_delegation=goal_delegation, on_busy=on_busy)
    delivery = prepare(service, decision, mission_id)
    # The card is a suspended decision bound to this exact attempt: refuse
    # with a named reason when its digest, expiry or policy version moved.
    from agentos import approval_binding
    from agentos.delivery_cards import recovery_action_digest
    approval_binding.revalidate(
        approval_binding.binding_of(decision),
        digest=recovery_action_digest(delivery.run.id, delivery.pr.payload,
                                      mode=str(decision.payload.get("delivery_mode") or "")))
    if automatic and delivery.retry_gate_id is not None:
        raise StorageError('storage.delivery_explicit_retry_required')
    if goal_delegation is not None:
        delivery = replace(delivery, goal_delegation=dict(goal_delegation))
        require_maintenance(service, delivery)
    repository = delivery.mission.payload["repository"]
    identity = service._canonical_repository_identity(repository)
    if service._canonical_repository_identity(delivery.allocation.worktree_path) != identity:
        raise StorageError("storage.delivery_repository_binding_mismatch")
    lock = acquire_repository_lock(service, repository, approver=approver, wait=wait, on_busy=on_busy)
    if lock is None:
        return False
    holder = None
    handoff = contextlib.ExitStack()
    try:
        # Held from the gate through the push, so a core release cannot
        # restart the core between them (agentos.deploy.merge_handoff).
        handoff.enter_context(merge_handoff(service.state_root, wait_seconds=MERGE_HANDOFF_WAIT_SECONDS))
        remote = service.remote_factory(Path(delivery.allocation.worktree_path))
        grant = service.merge_grants.automatic(repository["slug"])
        if automatic and grant is None:
            raise StorageError("storage.delivery_merge_grant_stale")
        prospective = prospective_merge_authority(verification=repository.get("canonical_verification"),
                base_branch=delivery.record.base_branch, grant=grant, remote=remote)
        if not prospective and not callable(getattr(remote, "merge_exact_head_once", None)):
            raise StorageError("storage.native_delivery_execution_unavailable")
        observed = remote.observe_repository_identity(delivery.record)
        with service.graph.transaction() as tx:
            observed_fields(tx, delivery.pr, observed)
        if not observe_open(service, delivery, remote):
            return False
        holder = [attempts.reserve(service.graph, decision, mission_id, approver=approver,
                                  expected_epoch=service.registry.epoch, lease_seconds=LEASE_SECONDS)]
        issued, settled = False, False
        from . import delivery_merge
        try:
            gate, failure = compose_renewing(service, delivery, remote, approver, holder,
                                            composer=None if prospective else delivery_merge.compose)
            if failure is not None and failure.get("reobserve") is True:
                if not observe_open(service, delivery, remote):
                    return True
                raise StorageError("storage.delivery_observation_changed")
            if failure is not None:
                raise GateBlocked(failure)
            if not observe_open(service, delivery, remote):
                return True
            observed = remote.observe_repository_identity(delivery.record)
            inputs = remote.resolve_merge_inputs(delivery.record)
            holder[0] = delivery_call.renew(service.graph, holder[0], lease_seconds=LEASE_SECONDS)
            proof = attempts.record_inputs(service.graph, holder[0], inputs, repository=observed)
            grant = service.merge_grants.automatic(repository["slug"]) if prospective or automatic else None
            if (prospective or automatic) and grant is None:
                raise StorageError("storage.delivery_merge_grant_stale")
            require_maintenance(service, delivery)
            holder[0] = attempts.issue(service.graph, holder[0], gate, proof)
            issued = True
            # The grant is mutable outside PostgreSQL. Retain the existing
            # final grant check immediately before the only provider mutation.
            if prospective:
                from agentos.protected_acceptance import require_suite
                require_suite(service,dict(delivery.mission.payload))
                require_maintenance(service, delivery, gate=gate)
                grant = service.merge_grants.automatic(repository["slug"])
                if grant is None:
                    raise StorageError("storage.delivery_merge_grant_stale")
                delegated_by = service.merge_grants.attribution(grant)
                _, result = brokered_push_gated_main(
                    remote, delivery.record, gate.payload, broker=service.access_broker,
                    workspace=getattr(remote, "repository_root", delivery.allocation.worktree_path),
                    mission_id=mission_id, run_id=delivery.run.id,
                    merge_grants=service.merge_grants, merge_grant=grant)
            else:
                delegated_by = approver
                result = delivery_merge.merge(service, delivery, remote, expected_base=gate.payload["base"], claim=holder[0], automatic=automatic)
            if (result.get("merged") is not True or re.fullmatch(r"[0-9a-fA-F]{40}", str(result.get("sha") or "")) is None
                    or prospective and result["sha"] != gate.payload["prospective"]):
                raise StorageError("storage.delivery_provider_outcome_unsettled")
            receipt = record_completion(service.graph, delivery.run.id, reviewed_record(delivery),
                {"effect": "merge", "run": delivery.run.id, "sha": result["sha"], "url": delivery.record.url,
                 "head_commit": reviewed_head(delivery), "delegated_by": delegated_by,
                 "composition_gate_receipt": gate.id, "composition_gate": dict(gate.payload)},
                event=("delivery.merged", {"sha": result["sha"], "delegated_by": delegated_by}))
            settled = True
            service._finalize_merged(mission_id, receipt=receipt)
            return True
        except GateBlocked as exc:
            if exc.result.get("blocker") == "recompose_reverify":
                try:
                    attempts.abort_unissued(service.graph, holder[0])
                except StorageError:
                    return block(service, delivery, holder[0], exc.result, approver, issued=False)
                service._record_recompose_blockage(mission_id, delivery.run, delivery.pr, reviewed_record(delivery),
                                                   exc.result["evidence"], approver)
                return True
            return block(service, delivery, holder[0], exc.result, approver, issued=False)
        except DeliveryPreflightRefused as exc:
            try:
                if getattr(exc, "gated_main_refusal_safe", True) is not True:
                    raise StorageError("storage.delivery_refusal_binding_mismatch")
                delivery_call.refuse(service.graph, holder[0], exc)
            except Exception:
                return block(service, delivery, holder[0], {"merged": False, "reason": "delivery_outcome_unsettled",
                    "blocker": "composition_delivery_error", "detail": str(exc)[:1000]}, approver, issued=True)
            service.delivery._defer_github(mission_id, delivery.run, exc, stage="operator_merge", delegated_by=approver)
            service._record_merge_blockage(mission_id, delivery.run, delivery.pr, reviewed_record(delivery),
                {"merged": False, "reason": exc.code, "blocker": "composition_delivery_error", "detail": str(exc)[:1000]},
                approver, create_receipt=False)
            return True
        except delivery_merge.MergeNotCalled as exc:
            # The merge call never ran, so this holder settles its own issued
            # intent and the Build gets the ordinary blocker. A claim it can
            # no longer hold stays unsettled.
            cause = exc.error
            service.delivery._defer_github(mission_id, delivery.run, cause, stage="operator_merge", delegated_by=approver)
            result = {"merged": False, "reason": failure_reason(cause),
                      "blocker": "composition_delivery_error", "detail": str(cause)[:1000]}
            try:
                attempts.abort_merge_not_called(service.graph, holder[0])
            except Exception:
                return block(service, delivery, holder[0], result, approver, issued=True)
            service._record_merge_blockage(mission_id, delivery.run, delivery.pr, reviewed_record(delivery),
                                           result, approver, create_receipt=False)
            return True
        except Exception as exc:
            if settled:
                raise
            service.delivery._defer_github(mission_id, delivery.run, exc, stage="operator_merge", delegated_by=approver)
            return block(service, delivery, holder[0], {"merged": False, "reason": failure_reason(exc),
                "blocker": "composition_delivery_error", "detail": str(exc)[:1000]}, approver, issued=issued)
    except Exception as exc:
        if holder is None and service.delivery._defer_github(
                mission_id, delivery.run, exc, stage="operator_merge", delegated_by=approver) is not None:
            return False
        raise
    finally:
        try:
            handoff.close()
        finally:
            lock.release()
