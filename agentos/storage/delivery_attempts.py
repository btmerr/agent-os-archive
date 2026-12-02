"""One recorded delivery attempt; an uncertain provider call never becomes a retry."""

import json
import re
from datetime import datetime, timedelta
from uuid import UUID, uuid4

from .database import StorageError
from .delivery_decisions import mission_row
from .delivery_recovery_cards import answers, bound_card, latest as latest_card, reviewed
from .delivery_settlement import binding, receipt_detail, related
from .journal import append, envelopes
from . import delivery_attempt_heads as heads
from . import delivery_repository

KIND = "delivery.attempt_changed"
TERMINAL = {"aborted", "merged", "closed"}
MERGE_NOT_CALLED = "provider_merge_not_called"
QUIET_OPEN = "quiet_open_unmerged"
#: Refusals that leave a quiet OPEN read unsettled rather than failing the sweep.
QUIET_OPEN_PENDING = {"storage.delivery_observation_binding_mismatch", "storage.delivery_worker_quiescence_required",
                      "storage.delivery_main_reconciliation_required"}
#: The merge call follows a held (unexpired) claim at once, so an observation
#: made this long after the lease expired cannot race a call still in flight.
QUIESCENT_AFTER_LEASE = timedelta(minutes=15)


def latest(tx, mission_id, *, before_position=None):
    if before_position is not None and (type(before_position) is not int or before_position < 1):
        raise ValueError('storage.invalid_delivery_position')
    row = tx.conn.execute("SELECT body FROM journal WHERE workspace_id=%s AND project_id=%s AND stream=%s "
        "AND (%s::bigint IS NULL OR position<%s) ORDER BY version DESC LIMIT 1",
        (tx.scope.workspace, tx.project, f"delivery-attempt:{mission_id}", before_position, before_position)).fetchone()
    fact = json.loads(bytes(row["body"])) if row else None
    if fact and (fact["kind"] != KIND or fact["payload"]["mission_id"] != mission_id):
        raise StorageError("storage.delivery_attempt_history_mismatch")
    return fact


def history(tx, mission_id):
    """Every recorded attempt phase change, oldest first, with its journal time."""
    rows = tx.conn.execute("SELECT body,recorded_at FROM journal WHERE workspace_id=%s AND project_id=%s "
        "AND stream=%s AND kind=%s ORDER BY version", (tx.scope.workspace, tx.project,
        f"delivery-attempt:{mission_id}", KIND)).fetchall()
    return [{**json.loads(bytes(row["body"]))["payload"], "recorded_at": row["recorded_at"].isoformat()}
            for row in rows]


def ensure_settled(tx, mission_id):
    fact = latest(tx, mission_id)
    if fact and fact["payload"]["phase"] not in TERMINAL:
        raise StorageError("storage.delivery_outcome_unsettled")


def ensure_transition(tx, mission_id, run_id, state):
    ensure_settled(tx, mission_id)
    fact = latest(tx, mission_id)
    if fact and fact["payload"]["run_id"] == run_id:
        outcome = fact["payload"]["phase"]
        if outcome in {"merged", "closed"} and state != ("MERGED" if outcome == "merged" else "CANCELLED"):
            raise StorageError("storage.delivery_already_settled")


def epoch(tx):
    row = tx.conn.execute("SELECT epoch,source_position FROM process_registry_fences WHERE workspace_id=%s AND project_id=%s",
                          (tx.scope.workspace, tx.project)).fetchone()
    return row if row else {"epoch": 0, "source_position": 0}


def record(tx, prior, payload):
    version = prior["version"] + 1 if prior else 0
    position = append(tx.conn, tx.scope, tx.project, stream=f"delivery-attempt:{payload['mission_id']}",
                      version=version, kind=KIND, payload=payload)
    heads.write(tx, payload, version, position)
    return {"version": version, "position": position, "payload": payload}


def reconciled_head(tx, run, pr):
    """The head a baselines conflict resolution pushed onto this reviewed PR, or None.

    Only Agent OS's own resolution of this run's reviewed head qualifies; any
    other head change still fails the delivery observation binding.
    """
    resolutions = [node for node in related(tx, pr.id, "receipt_of", "in")
                   if node.type == "Receipt" and node.payload.get("effect") == "merge_reconciliation"
                   and node.payload.get("run") == run.id and node.payload.get("push") == "ok"
                   and node.payload.get("provenance") == "baselines_conflict_resolution"
                   and node.payload.get("delivered_head") == pr.payload["head_commit"]
                   and re.fullmatch(r"[0-9a-fA-F]{40}", str(node.payload.get("reconciled_head") or "")) is not None]
    newest = max(resolutions, key=lambda node: (node.created_at, node.id), default=None)
    return newest.payload["reconciled_head"] if newest else None


def reserve(graph, decision, mission_id, *, approver, expected_epoch, lease_seconds=300):
    if type(lease_seconds) is not int or not 1 <= lease_seconds <= 3600:
        raise ValueError("storage.invalid_delivery_lease")
    with graph.transaction() as tx:
        if type(expected_epoch) is not int or epoch(tx)["epoch"] != expected_epoch:
            raise StorageError("storage.delivery_worker_fenced")
        card = tx.require(decision.id)
        if card.digest != decision.digest:
            raise StorageError("storage.delivery_decision_binding_mismatch")
        mission, run, pr = binding(tx, str(card.payload.get("run_id") or ""))
        row = mission_row(tx, mission_id, run.id)
        if mission.id != mission_id or row["state"] != "DRAFT_READY":
            raise StorageError("storage.delivery_state_changed")
        bound_card(tx, card, mission_id, run, pr)
        reviewed(tx, run, pr.payload["head_commit"])
        if re.fullmatch(r"[0-9a-fA-F]{40}", str(pr.payload["head_commit"])) is None:
            raise StorageError("storage.delivery_binding_mismatch")
        if answers(tx, card) or latest_card(tx, card.payload["delivery_episode"]).id != card.id:
            raise StorageError("storage.delivery_decision_already_answered")
        ensure_settled(tx, mission_id)
        heads.project_idle(tx)
        if tx.conn.execute("SELECT 1 FROM github_deferrals WHERE workspace_id=%s AND project_id=%s AND run_id=%s LIMIT 1",
                           (tx.scope.workspace, tx.project, run.id)).fetchone():
            raise StorageError("storage.delivery_hold_reconciliation_required")
        if any(node.type == "Receipt" and node.payload.get("run") == run.id
               and node.payload.get("effect") in {"merge", "pull_request_closed"}
               for node in related(tx, pr.id, "receipt_of", "in")):
            raise StorageError("storage.delivery_already_settled")
        now = tx.conn.execute("SELECT clock_timestamp() AS now").fetchone()["now"]
        payload = {"attempt_id": str(uuid4()), "token": str(uuid4()), "principal": str(tx.scope.principal),
            "mission_id": mission_id, "run_id": run.id, "pr_id": pr.id, "pr_digest": pr.digest,
            "decision_id": card.id, "decision_digest": card.digest, "mode": card.payload["delivery_mode"],
            "reviewed_head": pr.payload["head_commit"], "reconciled_head": reconciled_head(tx, run, pr),
            "workflow_version": row["version"],
            "epoch": epoch(tx)["epoch"], "reserved_at": now.isoformat(),
            "lease_until": (now + timedelta(seconds=lease_seconds)).isoformat(),
            "phase": "reserved", "gate_id": None, "inputs_id": None, "receipt_id": None, "observation_id": None}
        from .landing_jobs import attempt_origin
        answer = tx.put_node("Answer", {"choice": "resume", "approver": approver,
            "delivery_episode": card.payload["delivery_episode"], "delivery_mode": card.payload["delivery_mode"],
            "delivery_attempt": payload["attempt_id"], **attempt_origin(graph)}, {"creator": approver})
        tx.put_edge(answer.id, card.id, "answers")
        return record(tx, latest(tx, mission_id), payload)


def held(tx, claim, *, phase):
    body = claim["payload"]
    current = latest(tx, body["mission_id"])
    if (not current or current["version"] != claim["version"] or current["payload"] != body
            or body["principal"] != str(tx.scope.principal) or body["phase"] != phase
            or epoch(tx)["epoch"] != body["epoch"]):
        raise StorageError("storage.delivery_claim_lost")
    alive = tx.conn.execute("SELECT %s::timestamptz>clock_timestamp() AS alive", (body["lease_until"],)).fetchone()["alive"]
    if not alive:
        raise StorageError("storage.delivery_claim_lost")
    mission, run, pr = binding(tx, body["run_id"])
    row = mission_row(tx, body["mission_id"], run.id)
    if (mission.id != body["mission_id"] or pr.id != body["pr_id"] or pr.digest != body["pr_digest"]
            or row["state"] != "DRAFT_READY" or row["version"] != body["workflow_version"]):
        raise StorageError("storage.delivery_binding_mismatch")
    reviewed(tx, run, body["reviewed_head"])
    card = tx.require(body["decision_id"])
    bound_card(tx, card, mission.id, run, pr)
    recorded = answers(tx, card)
    if (card.digest != body["decision_digest"] or len(recorded) != 1
            or recorded[0].payload.get("choice") != "resume"
            or recorded[0].payload.get("delivery_attempt") != body["attempt_id"]
            or latest_card(tx, card.payload["delivery_episode"]).id != card.id):
        raise StorageError("storage.delivery_answer_binding_mismatch")
    return current, run, pr


def record_inputs(graph, claim, inputs, *, repository):
    """Record fresh remote commits and stable repository identity before issuance."""
    with graph.transaction() as tx:
        _, run, pr = held(tx, claim, phase="reserved")
        if any(re.fullmatch(r"[0-9a-fA-F]{40}", str(inputs.get(field) or "")) is None for field in ("base", "candidate")):
            raise StorageError("storage.delivery_inputs_invalid")
        identity = delivery_repository.observed_fields(tx, pr, repository)
        observed = tx.put_node("Event", {"kind": "delivery.merge_inputs_observed", "run": run.id,
            "pr_id": pr.id, "base": inputs["base"], "candidate": inputs["candidate"], "read_only": True, **identity},
            {"creator": str(tx.scope.principal)})
        tx.put_edge(run.id, observed.id, "produced")
        return observed


def created_at(tx, identity):
    row = tx.conn.execute("SELECT position FROM journal WHERE workspace_id=%s AND project_id=%s "
        "AND stream=%s AND kind='graph.node_created'",
        (tx.scope.workspace, tx.project, f"node:{identity}")).fetchone()
    return row["position"] if row else 0


def issue(graph, claim, gate, inputs):
    """Commit the right to make the provider call once, before it can happen."""
    with graph.transaction() as tx:
        current, run, pr = held(tx, claim, phase="reserved")
        heads.project_idle(tx, except_mission=run.provenance["mission"])
        proof = tx.require(gate.id)
        targets = related(tx, proof.id, "receipt_of")
        payload = proof.payload
        # A recorded baselines conflict resolution moved the PR head; the gate
        # proves that pushed head while the review stays bound to reviewed_head.
        candidate = current["payload"].get("reconciled_head") or current["payload"]["reviewed_head"]
        if (proof.digest != gate.digest or proof.type != "Receipt"
                or payload.get("effect") != "prospective_merge_gate" or payload.get("run") != run.id
                or payload.get("disposition") != "green" or payload.get("candidate") != candidate
                or re.fullmatch(r"[0-9a-fA-F]{40}", str(payload.get("base") or "")) is None
                or len(targets) != 1 or targets[0].id != pr.id):
            raise StorageError("storage.delivery_gate_binding_mismatch")
        observed = tx.require(inputs.id)
        producers = related(tx, observed.id, "produced", "in")
        identity = delivery_repository.catalog_fields(tx, pr)
        if (observed.digest != inputs.digest or observed.type != "Event"
                or observed.payload != {"kind": "delivery.merge_inputs_observed", "run": run.id, "pr_id": pr.id,
                    "base": payload["base"], "candidate": payload["candidate"], "read_only": True, **identity}
                or len(producers) != 1 or producers[0].id != run.id
                or created_at(tx, observed.id) <= max(current["position"], created_at(tx, proof.id))):
            raise StorageError("storage.delivery_gate_stale")
        return record(tx, current, {**current["payload"], "phase": "issued", "gate_id": proof.id, "inputs_id": observed.id})


def issue_redelivery(graph, claim, proof, inputs):
    """Issue only a redelivery proof, never a prospective-merge gate."""
    with graph.transaction() as tx:
        current, run, pr = held(tx, claim, phase="reserved")
        heads.project_idle(tx, except_mission=run.provenance["mission"])
        from .delivery_redelivery import validate_issue
        validate_issue(tx, current, run, pr, proof, inputs)
        return record(tx, current, {**current["payload"], "phase": "issued",
                                   "gate_id": proof.id, "inputs_id": inputs.id})


def abort_unissued(graph, claim):
    """Only the current, unexpired holder can prove its call was never issued."""
    with graph.transaction() as tx:
        current, _, _ = held(tx, claim, phase="reserved")
        return record(tx, current, {**current["payload"], "phase": "aborted"})


def abort_merge_not_called(graph, claim):
    """Only the current, unexpired holder can prove its issued merge call never ran."""
    with graph.transaction() as tx:
        current, _, _ = held(tx, claim, phase="issued")
        return record(tx, current, {**current["payload"], "phase": "aborted", "abandoned": MERGE_NOT_CALLED})


def ended_unissued(graph, claim):
    """Whether the record proves this claim's attempt ended, or now ends, with no issued call.

    A holder whose lease lapsed cannot abort its own claim, so it used to
    report an unsettled outcome although nothing was issued. The record
    decides: an attempt never recorded as issued that is already aborted is
    settled, and a reserved one whose lease expired is abandoned exactly as
    the recovery sweep would (abandon_unissued_in). An issued, unexpired or
    missing attempt stays unsettled.
    """
    body = claim["payload"]
    with graph.transaction() as tx:
        phases = [row["phase"] for row in history(tx, body["mission_id"])
                  if row.get("attempt_id") == body["attempt_id"]]
        if not phases or "issued" in phases:
            return False
        if phases[-1] == "aborted":
            return True
        current = latest(tx, body["mission_id"])
        return (current["payload"]["attempt_id"] == body["attempt_id"]
                and abandon_unissued_in(tx, body["mission_id"], require_expired=True))


def lease_quiet(tx, body):
    """Whether the lease expired at least the quiescence window ago, now."""
    row = tx.conn.execute("SELECT clock_timestamp()>=%s::timestamptz+%s AS quiet",
                          (body["lease_until"], QUIESCENT_AFTER_LEASE)).fetchone()
    return bool(row["quiet"])


def quiescent(tx, body, position):
    """A fence after the attempt, or a lease expired long before the observation."""
    fence = epoch(tx)
    if fence["epoch"] > body["epoch"] and position > fence["source_position"]:
        return True
    row = tx.conn.execute("SELECT recorded_at>=%s::timestamptz+%s AS quiet FROM journal "
        "WHERE workspace_id=%s AND project_id=%s AND position=%s",
        (body["lease_until"], QUIESCENT_AFTER_LEASE, tx.scope.workspace, tx.project, position)).fetchone()
    return bool(row and row["quiet"])


def in_progress(tx, mission_id):
    """The current non-terminal attempt with its lease and age, or None."""
    current = latest(tx, mission_id)
    if current is None or current["payload"]["phase"] in TERMINAL:
        return None
    body = current["payload"]
    row = tx.conn.execute("SELECT %s::timestamptz>clock_timestamp() AS alive, "
        "extract(epoch from clock_timestamp()-%s::timestamptz) AS age",
        (body["lease_until"], body.get("reserved_at") or body["lease_until"])).fetchone()
    return {**body, "lease_alive": bool(row["alive"]), "age_seconds": max(0, int(row["age"] or 0))}


def abandon_unissued_in(tx, mission_id, *, require_expired=False):
    """Mark a reserved, never-issued attempt aborted once its holder provably cannot act.

    Without ``require_expired`` the worker epoch must have moved on. With
    it, an expired lease alone is the proof (owner decision, 2026-09-25):
    held() refuses every renew, issue and abort once the database clock
    passes lease_until, so the holder can never reach the provider call.
    An unexpired lease is never abandoned. The return value says whether
    an attempt was abandoned.
    """
    current = latest(tx, mission_id)
    if current is None or current["payload"]["phase"] != "reserved":
        if require_expired:
            return False
        raise StorageError("storage.delivery_unissued_proof_required")
    body = current["payload"]
    mission, _, pr = binding(tx, body["run_id"])
    if mission.id != mission_id or pr.id != body["pr_id"] or pr.digest != body["pr_digest"]:
        raise StorageError("storage.delivery_binding_mismatch")
    if require_expired:
        if tx.conn.execute("SELECT %s::timestamptz>clock_timestamp() AS alive",
                           (body["lease_until"],)).fetchone()["alive"]:
            return False
    elif epoch(tx)["epoch"] <= body["epoch"]:
        raise StorageError("storage.delivery_worker_quiescence_required")
    record(tx, current, {**body, "phase": "aborted",
                         "abandoned": "lease_expired" if require_expired else "reconciled_unissued"})
    return True


def reconcile_unissued(graph, mission_id):
    """A stopped, fenced worker with no issued-call record grants no replay right."""
    with graph.transaction() as tx:
        abandon_unissued_in(tx, mission_id)
        return latest(tx, mission_id)


def reconcile(graph, mission_id, receipt):
    """Observe a new exact PR receipt; do not acknowledge or replay an old call."""
    with graph.transaction() as tx:
        return reconcile_in(tx, mission_id, receipt)


def reconcile_in(tx, mission_id, receipt):
    current = latest(tx, mission_id)
    if current is None:
        raise StorageError("storage.delivery_attempt_missing")
    body = current["payload"]
    mission, run, pr = binding(tx, body["run_id"])
    if mission.id != mission_id or pr.id != body["pr_id"] or pr.digest != body["pr_digest"]:
        raise StorageError("storage.delivery_binding_mismatch")
    proof = tx.require(receipt.id)
    closed = proof.payload.get("effect") == "pull_request_closed"
    if (proof.type != "Receipt" or proof.digest != receipt.digest or proof.payload.get("run") != run.id
            or proof.payload.get("effect") not in {"merge", "pull_request_closed"}):
        raise StorageError("storage.delivery_receipt_binding_mismatch")
    receipt_detail(tx, proof, pr, closed=closed)
    if not closed and proof.payload.get("head_commit") != body["reviewed_head"]:
        raise StorageError("storage.delivery_receipt_binding_mismatch")
    if body["phase"] in TERMINAL:
        if body["receipt_id"] == proof.id:
            return current
        raise StorageError("storage.delivery_receipt_conflict")
    created = tx.conn.execute("SELECT position FROM journal WHERE workspace_id=%s AND project_id=%s "
        "AND stream=%s AND kind='graph.node_created'",
        (tx.scope.workspace, tx.project, f"node:{proof.id}")).fetchone()
    if created is None or created["position"] <= current["position"]:
        raise StorageError("storage.delivery_observation_stale")
    # A closed PR can reopen. Reconciliation requires the existing recovery
    # fence contract (old workers stopped) or a long-expired lease, then a
    # fresh closed observation.
    if closed and body["phase"] == "issued" and not quiescent(tx, body, created["position"]):
        raise StorageError("storage.delivery_worker_quiescence_required")
    if closed and body["phase"] == "issued":
        if body["mode"] == "recover":
            raise StorageError("storage.delivery_outcome_unsettled")
        from .delivery_main_recovery import require_unperformed
        require_unperformed(tx, current, run, pr)
    return record(tx, current, {**body, "phase": "closed" if closed else "merged", "receipt_id": proof.id})


def open_unperformed(tx, mission_id, observation):
    """The issued merge attempt a fresh, exact-head, unmerged OPEN read proves
    unperformed once its worker is quiescent; refuses otherwise."""
    current = latest(tx, mission_id)
    if current is None or current["payload"]["phase"] != "issued":
        raise StorageError("storage.delivery_issued_proof_required")
    body = current["payload"]
    if body["mode"] == "recover":
        raise StorageError("storage.delivery_outcome_unsettled")
    mission, run, pr = binding(tx, body["run_id"])
    proof = tx.require(observation.id)
    producers = related(tx, proof.id, "produced", "in")
    detail = proof.payload
    if (mission.id != mission_id or pr.id != body["pr_id"] or pr.digest != body["pr_digest"]
            or proof.digest != observation.digest or proof.type != "Event"
            or detail.get("kind") != "delivery.pull_request_observed" or detail.get("read_only") is not True
            or detail.get("pull_request_state") != "OPEN" or detail.get("observed_head") != body["reviewed_head"]
            or detail.get("recorded_head") != body["reviewed_head"]
            or any(detail.get(field) != pr.payload[field] for field in ("repository", "number", "url"))
            or any(field not in detail or detail[field] is not None for field in ("merge_commit", "merged_at"))
            or len(producers) != 1 or producers[0].id != run.id):
        raise StorageError("storage.delivery_observation_binding_mismatch")
    if not quiescent(tx, body, created_at(tx, proof.id)):
        raise StorageError("storage.delivery_worker_quiescence_required")
    from .delivery_main_recovery import require_unperformed
    require_unperformed(tx, current, run, pr)
    return current, proof


def reconcile_open(graph, mission_id, observation):
    """An owner can settle an unperformed call after stopped-worker fencing or a
    long-expired lease, and a fresh OPEN read."""
    with graph.transaction() as tx:
        role = tx.conn.execute("SELECT role FROM memberships WHERE workspace_id=%s AND project_id=%s AND principal_id=%s",
                              (tx.scope.workspace, tx.project, tx.scope.principal)).fetchone()
        if not role or role["role"] != "owner":
            raise StorageError("storage.delivery_owner_required")
        current, proof = open_unperformed(tx, mission_id, observation)
        return record(tx, current, {**current["payload"], "phase": "aborted", "observation_id": proof.id})


def settle_quiet_open(graph, mission_id, observation):
    """Abort an issued merge attempt whose lease expired QUIESCENT_AFTER_LEASE ago
    when a fresh OPEN read shows its reviewed head unmerged.

    The observation sweep needs no owner: the long-expired lease is the proof
    the holder stopped, and reconcile_open's checks bind the read. Main is
    never read here, so a prospective gate settles only on main evidence
    already recorded. Any unmet condition returns None and records nothing.
    """
    try:
        with graph.transaction() as tx:
            current = latest(tx, mission_id)
            if (current is None or current["payload"]["phase"] != "issued" or current["payload"].get("mode") != "merge"
                    or not lease_quiet(tx, current["payload"])):
                return None
            current, proof = open_unperformed(tx, mission_id, observation)
            return record(tx, current, {**current["payload"], "phase": "aborted", "observation_id": proof.id,
                                        "abandoned": QUIET_OPEN})
    except StorageError as exc:
        if str(exc) in QUIET_OPEN_PENDING:
            return None
        raise


def verify(conn, workspace):
    history, seen = {}, set()
    for fact in envelopes(conn, workspace, KIND):
        body = fact["payload"]
        fields = {"attempt_id", "token", "principal", "mission_id", "run_id", "pr_id", "pr_digest",
                  "decision_id", "decision_digest", "mode", "reviewed_head", "workflow_version", "epoch",
                  "lease_until", "phase", "gate_id", "inputs_id", "receipt_id", "observation_id"}
        optional = {"reserved_at", "abandoned", "reconciled_head"}
        if (set(body) - optional != fields or type(body["workflow_version"]) is not int or body["workflow_version"] < 0
                or "reserved_at" in body and datetime.fromisoformat(body["reserved_at"]).tzinfo is None
                or body.get("reconciled_head") is not None
                and re.fullmatch(r"[0-9a-fA-F]{40}", str(body["reconciled_head"])) is None
                or "abandoned" in body and (body["phase"] != "aborted" or not isinstance(body["abandoned"], str))
                or type(body["epoch"]) is not int or body["epoch"] < 0 or body["mode"] not in {"merge", "recover"}
                or re.fullmatch(r"[0-9a-fA-F]{40}", body["reviewed_head"]) is None
                or datetime.fromisoformat(body["lease_until"]).tzinfo is None):
            raise StorageError("storage.delivery_attempt_history_mismatch")
        for field in ("attempt_id", "token", "principal"):
            UUID(body[field])
        key = (fact["project"], body["mission_id"])
        previous = history.get(key)
        prior = previous["payload"] if previous else None
        if (fact["stream"] != f"delivery-attempt:{body['mission_id']}"
                or fact["version"] != (previous["version"] + 1 if previous else 0)
                or body["phase"] not in TERMINAL | {"reserved", "issued"}):
            raise StorageError("storage.delivery_attempt_history_mismatch")
        if body["phase"] == "reserved":
            renewal = prior and prior["phase"] == "reserved" and prior["attempt_id"] == body["attempt_id"]
            if renewal:
                if (any(body[field] != prior[field] for field in body if field != "lease_until")
                        or datetime.fromisoformat(body["lease_until"]) <= datetime.fromisoformat(prior["lease_until"])):
                    raise StorageError("storage.delivery_attempt_history_mismatch")
            else:
                if (prior and prior["phase"] not in TERMINAL or body["attempt_id"] in seen
                        or any(body[field] is not None for field in ("gate_id", "inputs_id", "receipt_id", "observation_id"))):
                    raise StorageError("storage.delivery_attempt_history_mismatch")
                seen.add(body["attempt_id"])
        elif (prior is None or prior["phase"] in TERMINAL
                or body["phase"] == "issued" and prior["phase"] != "reserved"
                or any(body[field] != prior.get(field) for field in body
                       if field not in {"phase", "gate_id", "inputs_id", "receipt_id", "observation_id", "abandoned"})):
            raise StorageError("storage.delivery_attempt_history_mismatch")
        if (body["phase"] in {"merged", "closed"} and not isinstance(body["receipt_id"], str)
                or body["phase"] == "issued" and (not isinstance(body["gate_id"], str) or not isinstance(body["inputs_id"], str)
                                                  or body["receipt_id"] is not None or body["observation_id"] is not None)
                or body["phase"] == "aborted" and (body["receipt_id"] is not None
                    or body.get("abandoned") == MERGE_NOT_CALLED
                    and (prior["phase"] != "issued" or body["observation_id"] is not None)
                    or prior["phase"] == "issued" and body.get("abandoned") != MERGE_NOT_CALLED
                    and not isinstance(body["observation_id"], str)
                    or prior["phase"] == "reserved" and body["observation_id"] is not None)
                or prior and body["phase"] in TERMINAL
                and any(body[field] != prior[field] for field in ("gate_id", "inputs_id"))):
            raise StorageError("storage.delivery_attempt_history_mismatch")
        history[key] = fact
    return {**heads.compare(conn, workspace, history),
            "unsettled": sum(fact["payload"]["phase"] not in TERMINAL for fact in history.values())}
