"""Fenced native mechanical redelivery with durable, non-replayable outcomes."""

from dataclasses import replace
from pathlib import Path
import re

from agentos import approval_binding
from agentos.delivery_cards import recovery_action_digest
from agentos.ids import utc_now
from agentos.runner.deliver import brokered_merge_exact_head
from . import delivery_attempts as attempts, delivery_call
from .database import StorageError, require_project
from .delivery_execution import (
    LEASE_SECONDS, acquire_repository_lock, compose_renewing, failure_reason, observe_open, prepare,
    require_maintenance,
)
from .delivery_repository import catalog_fields, observed_fields
from .delivery_settlement import binding, finalize, record_completion, related
from .graph import GraphStore


def sha(value):
    return re.fullmatch(r"[0-9a-fA-F]{40}", str(value or "")) is not None


def receipt(tx, run, pr, payload, kind):
    proof = tx.put_node("Receipt", payload, {"creator": "agentos"})
    tx.put_edge(proof.id, pr.id, "receipt_of")
    event = tx.put_node("Event", {**payload, "kind": kind, "at": utc_now()}, {"creator": "agentos"})
    tx.put_edge(run.id, event.id, "produced")
    return proof


def record_evidence(graph, claim, payload, *, phase):
    with graph.transaction() as tx:
        _, run, pr = attempts.held(tx, claim, phase=phase)
        return receipt(tx, run, pr, {**payload, "attempt_id": claim["payload"]["attempt_id"]},
                       "mechanical_redelivery." + {"mechanical_redelivery_start": "started",
                       "mechanical_redelivery_proof": "proved", "mechanical_redelivery": "terminal"}[payload["effect"]])


def validate_issue(tx, current, run, pr, proof, inputs):
    """The exact mechanical proof and a newer read authorize one remote operation."""
    stored, observed = tx.require(proof.id), tx.require(inputs.id)
    body, evidence = current["payload"], stored.payload
    start = tx.require(str(evidence.get("start_receipt") or ""))
    if (body["mode"] != "recover" or stored.digest != proof.digest or stored.type != "Receipt"
            or evidence.get("effect") != "mechanical_redelivery_proof"
            or evidence.get("attempt_id") != body["attempt_id"] or evidence.get("run") != run.id
            or evidence.get("reviewed_head") != body["reviewed_head"]
            or evidence.get("old_head") != body["reviewed_head"]
            or evidence.get("disposition") != "ready_to_push" or not sha(evidence.get("new_head"))
            or evidence.get("diff_of_diffs", {}).get("equivalent") is not True
            or type(evidence.get("canonical_result", {}).get("exit_code")) is not int
            or evidence["canonical_result"]["exit_code"] != 0
            or evidence.get("canonical_result", {}).get("timed_out", False)
            or not evidence.get("canonical_command") or not sha(evidence.get("new_base"))
            or start.type != "Receipt" or start.payload.get("run") != run.id
            or start.payload.get("effect") != "mechanical_redelivery_start"
            or start.payload.get("attempt_id") != body["attempt_id"]
            or start.payload.get("reviewed_head") != body["reviewed_head"]
            or start.payload.get("new_base") != evidence.get("new_base")
            or [node.id for node in related(tx, stored.id, "receipt_of")] != [pr.id]
            or [node.id for node in related(tx, start.id, "receipt_of")] != [pr.id]):
        raise StorageError("storage.delivery_redelivery_proof_invalid")
    if (observed.digest != inputs.digest or observed.type != "Event"
            or observed.payload.get("kind") != "delivery.merge_inputs_observed"
            or observed.payload.get("run") != run.id or observed.payload.get("pr_id") != pr.id
            or observed.payload.get("base") != evidence["new_base"]
            or observed.payload.get("candidate") != body["reviewed_head"]
            or observed.payload.get("read_only") is not True
            or any(observed.payload.get(key) != value for key, value in catalog_fields(tx, pr).items())
            or [node.id for node in related(tx, observed.id, "produced", "in")] != [run.id]
            or attempts.created_at(tx, observed.id) <= attempts.created_at(tx, stored.id)
            or attempts.created_at(tx, start.id) >= attempts.created_at(tx, stored.id)):
        raise StorageError("storage.delivery_gate_stale")


def authority(service, delivery, decision, *, claim=None, phase="reserved", automatic=False):
    """Revalidate mutable authority at each remote-effect boundary."""
    approval_binding.revalidate(approval_binding.binding_of(decision),
        digest=recovery_action_digest(delivery.run.id, delivery.pr.payload, mode="recover"))
    approval_binding.require_launch(service.graph, delivery.mission.id, delivery.mission.payload,
                                    find=service._delivery_approval)
    require_maintenance(service, delivery)
    if automatic and service.merge_grants.automatic(delivery.record.repository) is None:
        raise StorageError("storage.delivery_merge_grant_stale")
    from agentos.protected_acceptance import require_suite
    require_suite(service, dict(delivery.mission.payload))
    if not service._verification_receipts_valid(delivery.run, delivery.allocation,
                                               dict(delivery.mission.payload), delivery.record.head_commit):
        raise StorageError("storage.delivery_verification_binding_mismatch")
    if claim is not None:
        with service.graph.transaction() as tx:
            attempts.held(tx, claim, phase=phase)


def fresh_inputs(service, delivery, remote, *, expected_base=None):
    observed = remote.observe_repository_identity(delivery.record)
    with service.graph.transaction() as tx:
        observed_fields(tx, delivery.pr, observed)
    if not observe_open(service, delivery, remote, record_outcome=False):
        raise StorageError("storage.delivery_observation_changed")
    inputs = remote.resolve_merge_inputs(delivery.record)
    if (inputs.get("candidate") != delivery.record.head_commit
            or inputs.get("head", delivery.record.head_commit) != delivery.record.head_commit
            or not sha(inputs.get("base"))
            or expected_base is not None and inputs["base"] != expected_base):
        raise StorageError("storage.delivery_inputs_changed")
    return inputs, observed


def settle(service, mission_id, terminal):
    """Settle the live driver's recorded outcome through the native store."""
    return settle_recorded(service.graph, mission_id, terminal)


def settle_recorded(graph, mission_id, terminal):
    """Consume recorded evidence; never construct a manager or remote."""
    with graph.transaction() as tx:
        current = attempts.latest(tx, mission_id)
        if current is None:
            raise StorageError("storage.delivery_attempt_missing")
        body = current["payload"]
        mission, run, pr = binding(tx, body["run_id"])
        stored = tx.require(terminal.id)
        evidence = stored.payload
        if (stored.digest != terminal.digest or stored.type != "Receipt" or body["mode"] != "recover"
                or evidence.get("effect") != "mechanical_redelivery"
                or evidence.get("attempt_id") != body["attempt_id"] or evidence.get("run") != run.id
                or evidence.get("reviewed_head") != body["reviewed_head"]
                or pr.id != body["pr_id"] or pr.digest != body["pr_digest"] or mission.id != mission_id
                or [node.id for node in related(tx, stored.id, "receipt_of")] != [pr.id]):
            raise StorageError("storage.delivery_receipt_binding_mismatch")
        if body["phase"] in attempts.TERMINAL:
            return body["phase"] == "merged"
        if evidence.get("remote_operation_invoked") is False:
            # Even an issued intent can prove its holder stopped before the
            # call. A later OPEN observation cannot provide this evidence.
            attempts.record(tx, current, {**body, "phase": "aborted",
                **({"observation_id": stored.id} if body["phase"] == "issued" else {})})
            return False
        merged = evidence.get("merge_result", {})
        if (evidence.get("final_disposition") != "merged" or merged.get("merged") is not True
                or not sha(merged.get("sha")) or body["phase"] != "issued"):
            return False  # Issued or uncertain: never grant a replay right.
        gate = tx.require(body["gate_id"])
        if evidence.get("proof_receipt") != gate.id or merged.get("head_commit") != gate.payload.get("new_head"):
            raise StorageError("storage.delivery_redelivery_proof_invalid")
    from agentos.runner.deliver import PullRequestRecord
    record = PullRequestRecord(number=pr.payload["number"], url=pr.payload["url"], repository=pr.payload["repository"],
        base_branch="main", head_branch=pr.payload["head_branch"], head_commit=body["reviewed_head"], is_draft=True)
    record_completion(graph, run.id, record, {"effect": "merge", "run": run.id, "sha": merged["sha"],
        "url": record.url, "head_commit": record.head_commit, "delegated_by": evidence["delegated_by"],
        "mechanical_redelivery_receipt": stored.id},
        event=("delivery.merged", {"sha": merged["sha"], "delegated_by": evidence["delegated_by"]}))
    return True


def reconcile_recorded(graph):
    """Restart settlement runs before delivery observation or worktree cleanup.

    The workflow outbox retains any resulting local effects for its normal
    worker. This boundary only consumes facts already written by the driver.
    """
    with graph.database.read_snapshot(graph.scope) as conn:
        require_project(conn, graph.scope, graph.project)
        role = conn.execute("SELECT role FROM memberships WHERE workspace_id=%s AND project_id=%s AND principal_id=%s",
                            (graph.scope.workspace, graph.project, graph.scope.principal)).fetchone()
        if not role or role["role"] not in {"owner", "writer"}:
            return
        tx = GraphStore(conn, graph.scope, graph.project, project_only=True)
        pending = tx.conn.execute("SELECT mission_id FROM delivery_attempt_heads "
            "WHERE workspace_id=%s AND project_id=%s AND phase IN ('reserved','issued')",
            (tx.scope.workspace, tx.project)).fetchall()
        recorded, expired = [], []
        for row in pending:
            fact = attempts.latest(tx, row["mission_id"])
            if fact["payload"]["mode"] != "recover":
                continue
            body = fact["payload"]
            _, _, pr = binding(tx, body["run_id"])
            terminals = [node for node in related(tx, pr.id, "receipt_of", "in") if node.type == "Receipt"
                         and node.payload.get("effect") == "mechanical_redelivery"
                         and node.payload.get("attempt_id") == body["attempt_id"]]
            if len(terminals) == 1:
                recorded.append((row["mission_id"], terminals[0]))
            elif not terminals and body["phase"] == "reserved":
                alive = conn.execute("SELECT %s::timestamptz>clock_timestamp() AS alive", (body["lease_until"],)).fetchone()
                if not alive["alive"]:
                    expired.append(row["mission_id"])
    for mission_id in expired:
        with graph.transaction() as tx:
            attempts.abandon_unissued_in(tx, mission_id, require_expired=True)
    for mission_id, terminal in recorded:
        if settle_recorded(graph, mission_id, terminal):
            finalize(graph, mission_id)


def reconcile(service, mission_id, *, decision=None):
    """Settle a recorded terminal result before any worktree-manager construction."""
    with service.graph.transaction() as tx:
        current = attempts.latest(tx, mission_id)
        if current is None or current["payload"]["mode"] != "recover":
            return False
        body = current["payload"]
        if decision is not None and (body["decision_id"] != decision.id or body["decision_digest"] != decision.digest):
            return False
        _, _, pr = binding(tx, body["run_id"])
        terminals = [node for node in related(tx, pr.id, "receipt_of", "in") if node.type == "Receipt"
                     and node.payload.get("effect") == "mechanical_redelivery"
                     and node.payload.get("attempt_id") == body["attempt_id"]]
    if len(terminals) != 1:
        return False
    if settle(service, mission_id, terminals[0]):
        # Reconciliation is local state settlement. Worktree cleanup belongs
        # to the normal cleanup sweep, never to this crash-recovery boundary.
        result = finalize(service.graph, mission_id)
        if result is not None:
            service._run_effects(result[0])
    return True


def perform(service, delivery, remote, decision, approver, holder, *, automatic=False):
    inputs, _ = fresh_inputs(service, delivery, remote)
    repository = delivery.mission.payload["repository"]
    trigger = {"mergeable": decision.payload.get("observed_mergeable"),
        "merge_state_status": decision.payload.get("observed_merge_state_status"),
        "head_commit": delivery.record.head_commit, "source": "owner_answered_watchdog_decision"}
    start = {"effect": "mechanical_redelivery_start", "run": delivery.run.id, "attempt": 1,
        "reviewed_head": delivery.record.head_commit, "old_head": delivery.record.head_commit,
        "old_base": str(repository.get("base_commit") or delivery.allocation.base_commit),
        "new_base": inputs["base"], "trigger": trigger, "delegated_by": approver, "url": delivery.record.url}
    started = record_evidence(service.graph, holder[0], start, phase="reserved")
    manager = service._worktree_manager(delivery.allocation.repository_root)
    verification = repository.get("canonical_verification")
    from agentos.service import CANONICAL_GATE_COMMAND
    argv = (CANONICAL_GATE_COMMAND.split() if "canonical_verification" not in repository
            else list(verification.get("argv") or []) if isinstance(verification, dict) else [])
    proof, _ = compose_renewing(service, delivery, remote, approver, holder,
        composer=lambda *_: (manager.mechanical_redelivery(delivery.allocation,
            expected_head=delivery.record.head_commit, old_base=start["old_base"],
            new_base=inputs["base"], base_branch=delivery.record.base_branch, canonical_argv=argv), None))
    evidence = {**start, **proof, "start_receipt": started.id, "push_result": {"pushed": False},
        "remote_operation_invoked": False, "final_disposition": proof.get("disposition")}
    issued = False
    try:
        if proof.get("disposition") == "ready_to_push":
            gate = record_evidence(service.graph, holder[0], {**evidence, "effect": "mechanical_redelivery_proof"},
                                   phase="reserved")
            # Refresh the claim and every mutable binding after the local gate.
            holder[0] = delivery_call.renew(service.graph, holder[0], lease_seconds=LEASE_SECONDS)
            inputs, observed = fresh_inputs(service, delivery, remote, expected_base=inputs["base"])
            observed = attempts.record_inputs(service.graph, holder[0], inputs, repository=observed)
            authority(service, delivery, decision, claim=holder[0], automatic=automatic)
            holder[0] = attempts.issue_redelivery(service.graph, holder[0], gate, observed)
            issued = True
            evidence["proof_receipt"] = gate.id
            authority(service, delivery, decision, claim=holder[0], phase="issued", automatic=automatic)
            evidence["remote_operation_invoked"] = True
            evidence["push_result"] = remote.push_mechanical_descendant(
                delivery.record, proof["new_head"], expected_base=inputs["base"])
            retry = replace(delivery.record, head_commit=proof["new_head"])
            authority(service, delivery, decision, claim=holder[0], phase="issued", automatic=automatic)
            service._gh_ready(remote, retry)
            authority(service, delivery, decision, claim=holder[0], phase="issued", automatic=automatic)
            outcome = brokered_merge_exact_head(remote, retry, broker=service.access_broker,
                mission_id=delivery.mission.id, run_id=delivery.run.id, merge_grants=service.merge_grants,
                reviewed_candidate_digest=service._approved_review_digest(delivery.run.id),
                expected_base=inputs["base"], delegated_by=approver, reviewed_head=retry.head_commit)
            result = {**dict(outcome.result or {}), "merged": outcome.ok,
                      "reason": (outcome.result or {}).get("reason", outcome.code)}
            evidence["merge_result"] = result
            evidence["final_disposition"] = "merged" if result.get("merged") else result["reason"]
    except Exception as exc:
        evidence["final_disposition"] = failure_reason(exc)
        evidence["push_result"] = {**evidence["push_result"], "error": str(exc)[:1000]}
        if evidence["push_result"].get("pushed"):
            try:
                authority(service, delivery, decision, claim=holder[0], phase="issued", automatic=automatic)
                evidence["remote_rollback"] = remote.restore_mechanical_head(
                    delivery.record, proof["new_head"], expected_base=inputs["base"])
                evidence["push_result"]["pushed"] = False
            except Exception as rollback:
                evidence["remote_rollback"] = {"restored": False, "error": str(rollback)[:1000]}
    finally:
        if proof.get("disposition") == "ready_to_push":
            evidence["local_restore"] = manager.restore_redelivery_head(
                delivery.allocation, expected_head=delivery.record.head_commit)
    terminal = record_evidence(service.graph, holder[0], {**evidence, "effect": "mechanical_redelivery"},
                               phase="issued" if issued else "reserved")
    return terminal


def resume(service, decision, mission_id, *, approver, wait=False, automatic=False, goal_delegation=None, on_busy=None):
    if reconcile(service, mission_id, decision=decision):
        return True
    delivery = prepare(service, decision, mission_id, mode="recover")
    if goal_delegation is not None:
        delivery = replace(delivery, goal_delegation=dict(goal_delegation))
    authority(service, delivery, decision, automatic=automatic)
    identity = service._canonical_repository_identity(delivery.mission.payload["repository"])
    if service._canonical_repository_identity(delivery.allocation.worktree_path) != identity:
        raise StorageError("storage.delivery_repository_binding_mismatch")
    lock = acquire_repository_lock(service, delivery.mission.payload["repository"],
                                   approver=approver, wait=wait, on_busy=on_busy)
    if lock is None:
        return False
    holder = None
    try:
        remote = service.remote_factory(Path(delivery.allocation.worktree_path))
        fresh_inputs(service, delivery, remote)
        authority(service, delivery, decision, automatic=automatic)
        holder = [attempts.reserve(service.graph, decision, mission_id, approver=approver,
                                   expected_epoch=service.registry.epoch, lease_seconds=LEASE_SECONDS)]
        terminal = perform(service, delivery, remote, decision, approver, holder, automatic=automatic)
        merged = settle(service, mission_id, terminal)
        if merged:
            service._finalize_merged(mission_id)
        else:
            result = {"merged": False, "reason": terminal.payload["final_disposition"],
                      "blocker": "mechanical_redelivery", "evidence": dict(terminal.payload)}
            with service.graph.transaction() as tx:
                current = attempts.latest(tx, mission_id)
            if current["payload"]["phase"] == "issued":
                service._set_blocked(mission_id, "Delivery outcome is not confirmed. Agent OS will not repeat the request.")
            service._record_merge_blockage(mission_id, delivery.run, delivery.pr, delivery.record,
                                           result, approver, create_receipt=False)
        return True
    finally:
        lock.release()
