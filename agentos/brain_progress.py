"""Deterministic progress pass that runs before each Operator model turn.

The pass advances existing work for the active goal:

* plan the next queued Idea in the goal's ordered target list while the
  goal has free mission capacity;
* send one corrective reply into the planning conversation of a Mission the
  binding review blocked, when its recovery hint recommends a replan;
* reconcile a planning job whose worker outcome is unknown, at its exact
  version.

For an explicitly selected repair monitor, it also retains one trusted
failure episode, advances an accepted repair plan under the ordinary Goal
delegation, resumes its approved native launch, and records deployed product
recovery. It never writes a diagnosis or patch plan on a model's behalf.

It grants no authority. Each candidate goes through the gates the Brain
itself uses: ``OperatorBrain._validate`` and ``_validate_semantics`` (goal
scope, target type, Idea state, job version), ``_trust_provenance``
(``brain_trust.classify_action``, the trust ledger, goal delegation grants
and maintenance grants) and ``_dispatch_board_proposal`` with its
``_execute`` effect checks (including ``brain_autopilot.effect_refusal``).
The pass acts only under an explicit owner grant or for a non-operational
action; anything the gates would ask about is skipped with a reason. It
never opens an authorization card to obtain missing authority. A blocked
repair uses the existing attention card to report the exact reason.

Authority evidence is prepared before any lock: the trust decision, the
grant's Decision and Answer, the goal, and the goal's capacity scope.
Inside the claim's transaction and again inside the effect's own write
transaction (``agentos.storage.effect_guard``) the pass compares current
facts against that evidence: ``brain.enabled``, the goal is not superseded
and its latest lifecycle fact is active, the grant still has exactly its
one owner Answer and is not revoked, the exact observed target (Idea head,
Mission version and conversation head), and, for planning, one narrow
count of the goal's in-flight work. Repair effects also validate their
retained source and admitted launch lineage.

The effect's transaction binds the accepted effect to the claim. A claim
with a bound effect is never acted on again. A claim with no effect is
released at once when its effect was refused or failed, or after
``STALE_CLAIM_SECONDS`` when the process stopped between claim and effect.
A precondition refusal (a pause, a goal or grant change, a full goal) is
not an attempt; only real attempts count toward ``CLAIM_ATTEMPTS``. A
target that keeps being refused waits a doubling backoff, so a recurring
race writes a bounded number of records and never exhausts valid work.

Records and return values carry stable codes, never exception text.

After the pass, the resident driver asks ``judgment_reasons`` whether the
state change needs a model turn. Routine changes are settled in code: a
Build moving between pipeline stages, a job queued or running, a planning
failure that the pass reconciles or the transient retry requeues, and the
pass's own planning. Anything else, and any pass block, still goes to the
model. ``status_brief`` renders ordinary goal status from the same facts:
result, current stage, blocker, next eligible action and timestamp. Neither
grants authority, sends a notification, or marks a goal complete; goal
completion still needs the goal's own acceptance evidence.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
import re
import sys
import traceback
from collections.abc import Mapping

from . import brain_trust
from . import core_release
from . import policy as policy_mod
from .graph import GraphError
from .storage.effect_guard import EffectRefused, guarded

CLAIM_KIND = "operator_brain.progress_claim"
EFFECT_KIND = "operator_brain.progress_effect"
#: Binds the exact Mission action claim a progress claim's reply created.
MISSION_CLAIM_KIND = "operator_brain.progress_mission_claim"
RELEASE_KIND = "operator_brain.progress_release"
OUTCOME_KIND = "operator_brain.progress_outcome"
SKIP_KIND = "operator_brain.progress_skip"
REPAIR_ADMISSION_KIND = "operator_brain.repair_launch_admitted"
REPAIR_ADMISSION_SCHEMA = "agentos.repair-launch-admission.v1"
REPAIR_ADMISSION_ACTOR = "agentos:repair-admission"
REPAIR_PATCH_ATTEMPTS = 2

STEP_PLAN = "fill_capacity"
STEP_REPLY = "corrective_reply"
STEP_RECONCILE = "reconcile_planning"
STEP_REPAIR = "advance_repair"
STEP_APPROVE = "approve_ready"

#: A Brain transport notice reports an engine outage the Brain already fails
#: over from; it never makes an approval unsafe (2026-11-04: one such card in
#: the autonomy trial held the next approval after the engine had recovered).
TRANSPORT_NOTICE_KIND = "operator_brain.transport_degraded"

#: Open cards that never hold an ordinary approval: ratifications, transport
#: notices, and the purely ceremonial cards (MissionService.CEREMONY_AUTO_ANSWER_CHOICES),
#: each with one fixed answer and no judgment. Any other card still holds
#: every approval in the goal. On 2026-10-29 an unanswered auto_merge_blocked
#: card for an old pull request held a new Build in SPEC_READY for 39 minutes.
NON_BLOCKING_CARD_KINDS = frozenset({
    brain_trust.RATIFICATION_KIND, "merged_head_mismatch", "delivery_recovery", "auto_merge_blocked",
    "pipeline_recovery", "operator_attention", TRANSPORT_NOTICE_KIND})
#: The Brain's own permission asks. Each names one Build or one planning
#: conversation, so it holds only that Build's approval, or the approvals of
#: Builds from that conversation. An ask that names neither holds every
#: approval. On 2026-11-05 Brain cancel, reply and retry-delivery asks held
#: every ready Build in the goal for hours.
BRAIN_ASK_KINDS = frozenset({brain_trust.AUTHORIZATION_KIND})
#: The reason a quick-pass approval records for a spec in the advisory
#: low-success shape band. Readiness passed and the guarded lane still
#: verifies and reviews the Build; holding it for a model turn left an
#: owner card open about 10 minutes per spec (2026-11-04).
QUICK_PASS_SHAPE_RATIONALE = ("Approved in the quick pass: the spec-shape band is advisory, "
                              "readiness passed, and the guarded lane still verifies and reviews the Build.")

#: Mission states that hold a goal slot: a spec waiting for approval, an
#: approved Mission waiting for admission, and a run with its aftermath.
IN_FLIGHT_STATES = frozenset({
    "SPEC_READY", "APPROVED", "RUNNING", "VERIFYING", "REVIEWING", "WAITING"})
LIVE_JOB_STATUSES = frozenset({"queued", "running"})
PLANNING_JOB_KINDS = frozenset({"reply", "plan_queued_idea", "new_idea", "planning"})
UNKNOWN_OUTCOME = "worker_outcome_unknown"
MESSAGE_LIMIT = 6000
#: Real planning attempts for one Idea family under one goal. A failed
#: planning job requeues the Idea as a new head; without a bound a permanent
#: failure would plan, fail and reconcile forever.
PLAN_ATTEMPTS = 2
#: Plans lost to a transient platform failure (the closed set in
#: agentos/planning_retry_transient.py: a turn cut by a restart, an engine
#: transport down) do not count against PLAN_ATTEMPTS, up to this many, so a
#: platform that keeps failing still cannot replan one Idea forever.
PLATFORM_LOSS_ALLOWANCE = 4
#: Real attempts for one exact target. Precondition refusals do not count.
CLAIM_ATTEMPTS = 2
#: A claim with no bound effect after this long is reconciled.
STALE_CLAIM_SECONDS = 600
#: Wait after a precondition refusal, doubled per consecutive refusal.
REFUSAL_BACKOFF_SECONDS = 60
REFUSAL_BACKOFF_CAP_SECONDS = 1800
_SAFE_CODE = re.compile(r"^[a-z][a-z0-9_.:-]{0,120}$")
#: The effects each step binds to its claim.
_BINDING_EFFECTS = {STEP_PLAN: "job.accept:plan_queued_idea",
                    STEP_REPLY: "job.accept:reply", STEP_RECONCILE: "job.reconcile",
                    STEP_REPAIR: "mission.effect_claim", STEP_APPROVE: "mission.effect_claim"}
#: Dispatch outcomes that mean "not now", not "tried and failed".
_NOT_ATTEMPTED = frozenset({"awaiting_human", "stale", "retired", "denied"})
_CRITERION_CODE = re.compile(r"^criterion(?:_unverified)?[.:]#?(\d+)$")


def _repair_nodes(graph, kind, *, creator=REPAIR_ADMISSION_ACTOR, before_id=None, **fields):
    from .storage.node_reads import iter_select
    return list(iter_select(graph, "Event", payload={"kind": kind, **fields},
                            provenance={"creator": creator}, before=before_id, newest_first=False))


def _repair_source(graph, mission, *, actor, seen=None, done=None):
    """Find audited derived-Idea lineage, never a Mission's asserted episode label.

    ``seen`` holds the Missions on the current path, so only a real loop is a
    cycle. ``done`` keeps each explored Mission's result: a supersession
    diamond (two paths to one older Build, as a cancel with superseded_by can
    record) is read once, not refused (2026-11-03, Build 01M6HQKY4W).
    """
    from . import brain_delegation as delegation
    seen = set() if seen is None else seen
    done = {} if done is None else done
    if mission.id in done:
        return done[mission.id]
    if mission.id in seen:
        raise EffectRefused("repair_lineage_cycle")
    seen.add(mission.id)
    idea = delegation.resolve_origin_idea(graph, mission)
    found = {}
    for identity in delegation._idea_family_ids(graph, idea):
        for event in _repair_nodes(graph, brain_trust.ACTION_EVENT_KIND, creator=actor,
                                   action="submit_idea", **{"result.idea_id": identity}):
            evidence_id = (event.payload.get("target") or {}).get("evidence_id")
            evidence = graph.get(evidence_id) if isinstance(evidence_id, str) else None
            if evidence is not None and evidence.payload.get("kind") == "operator_brain.monitor_episode":
                if not delegation.audit_delegated_effect(graph, event):
                    raise EffectRefused("repair_derivation_invalid")
                found[event.id] = (event, evidence)
    for _, prior in graph.neighbors(mission.id, edge_type="supersedes", direction="out"):
        if prior.type == "Mission":
            inherited = _repair_source(graph, prior, actor=actor, seen=seen, done=done)
            if inherited is not None:
                found[inherited[0].id] = inherited
    if len(found) > 1:
        raise EffectRefused("repair_lineage_ambiguous")
    seen.discard(mission.id)
    done[mission.id] = next(iter(found.values()), None)
    return done[mission.id]


def _repair_grant(graph, *, repository_identity, brain_epoch, actor, goal=None,
                  mission=None, decision_id=None, before_id=None):
    from . import brain_delegation as delegation
    candidates = ([graph.get(decision_id)] if decision_id else delegation._grant_decisions(
        graph, actor=actor, repository_identity=repository_identity,
        **({"goal_id": goal.id} if goal is not None else {})))
    for candidate in candidates:
        if candidate is None:
            continue
        try:
            decision, payload, goal_id, answer = delegation._require_grant(graph,
                {"decision_id": candidate.id}, action_class=brain_trust.CLASS_MISSION_APPROVAL,
                repository_identity=repository_identity, brain_epoch=brain_epoch, actor=actor, before_id=before_id)
            current = graph.require(goal_id)
            contract = delegation._derived_contract(current)
            if (not contract.repair_monitors or payload.get("repair_monitors") != list(contract.repair_monitors)
                    or goal is not None and goal.id != goal_id):
                continue
            if mission is not None and not delegation._mission_covered(graph, payload, mission,
                    goal_id=goal_id, actor=actor, brain_epoch=brain_epoch,
                    owner=delegation._answer_owner(answer), before_id=before_id):
                continue
            return current, decision, answer
        except delegation.DelegationError:
            continue
    raise EffectRefused("repair_authority_unavailable")


def _repair_reservation(graph, conn, reservation_id):
    row = conn.execute("SELECT r.*, c.principal_id, c.status AS claim_status, c.lease_until>clock_timestamp() AS lease_live, "
        "m.state AS mission_state, m.version AS mission_version "
        "FROM launch_reservations r JOIN capacity_claims c ON c.workspace_id=r.workspace_id "
        "AND c.reservation_id=r.reservation_id JOIN missions m ON m.workspace_id=r.workspace_id "
        "AND m.project_id=r.project_id AND m.id=r.mission_id "
        "WHERE r.workspace_id=%s AND r.project_id=%s AND r.reservation_id=%s",
        (graph.scope.workspace, graph.project, reservation_id)).fetchone()
    if row is None:
        raise EffectRefused("repair_reservation_missing")
    return row


def _repair_grant_record(goal, decision, answer):
    return {"decision_id": decision.id, "answer_id": answer.id, "goal_id": goal.id, "goal_digest": goal.digest}


def _repair_links(payload):
    return {payload[key] for key in ("mission_id", "episode_event_id", "derived_action_id", "approval_answer_id")} | {
        payload["grant"]["decision_id"], payload["grant"]["answer_id"], payload["binding"]["source_event_id"]} | set(payload["recurrence_witnesses"])


def _repair_recurrence_witnesses(graph, binding, goal, *, repository_identity, brain_epoch, before_id):
    from .system_health import validate_repair_recurrence
    prior = _repair_nodes(graph, REPAIR_ADMISSION_KIND, before_id=before_id,
                          **{"binding.monitor_key": binding["monitor_key"]})
    identities = {node.payload["binding"]["episode_id"] for node in prior} - {binding["episode_id"]}
    witnesses = {}
    for identity in identities:
        witness = validate_repair_recurrence(graph, prior_episode_id=identity,
            first_observation_id=binding["first_observation_id"], goal=goal,
            repository_identity=repository_identity, brain_epoch=brain_epoch, before_id=before_id)
        if witness is None:
            raise EffectRefused("repair_recurrence_unproven")
        witnesses[witness.id] = witness.digest
    return witnesses


def _repair_valid_admission(graph, conn, node, *, repository_identity, brain_epoch, actor):
    from . import brain_delegation as delegation
    from .mission import mission_digest
    from . import approval_binding
    payload = node.payload
    if (node.type != "Event" or node.provenance.get("creator") != REPAIR_ADMISSION_ACTOR
            or set(payload) != {"kind", "schema", "binding", "episode_event_id", "derived_action_id", "mission_id",
                "mission_digest", "run_id", "reservation_id", "host_id", "launch_epoch", "workflow_version", "principal",
                "approval_answer_id", "grant", "recurrence_witnesses"} or payload["schema"] != REPAIR_ADMISSION_SCHEMA):
        raise EffectRefused("repair_admission_invalid")
    mission = graph.require(payload["mission_id"])
    source = _repair_source(graph, mission, actor=actor)
    if source is None or (source[0].id, source[1].id) != (payload["derived_action_id"], payload["episode_event_id"]):
        raise EffectRefused("repair_admission_lineage_changed")
    goal, decision, answer = _repair_grant(graph, repository_identity=repository_identity,
        brain_epoch=brain_epoch, actor=actor, mission=mission, decision_id=payload["grant"]["decision_id"], before_id=node.id)
    binding = delegation.monitor_episode_binding(graph, goal, payload["binding"]["source_event_id"],
        repository_identity=repository_identity, brain_epoch=brain_epoch,
        first_observation_id=payload["binding"]["first_observation_id"],
        now=approval_binding.parse_time(node.created_at).timestamp())
    row = _repair_reservation(graph, conn, payload["reservation_id"])
    expected = {"mission_id": row["mission_id"], "run_id": row["run_id"], "host_id": str(row["host_id"]),
                "launch_epoch": row["epoch"], "workflow_version": row["workflow_version"], "principal": str(row["principal_id"])}
    approval = graph.require(payload["approval_answer_id"])
    witnesses = _repair_recurrence_witnesses(graph, binding, goal, repository_identity=repository_identity,
                                            brain_epoch=brain_epoch, before_id=node.id)
    if (any(payload[key] != value for key, value in expected.items()) or binding != payload["binding"]
            or binding["episode_id"] != source[1].payload["episode_id"]
            or payload["grant"] != _repair_grant_record(goal, decision, answer)
            or payload["recurrence_witnesses"] != witnesses
            or payload["mission_digest"] != mission_digest(dict(mission.payload))
            or approval.type != "Answer" or approval.payload.get("digest") != payload["mission_digest"]
            or approval.payload.get("choice") != "approve"
            or not _repair_links(payload).issubset({other.id for _, other in graph.neighbors(
                node.id, edge_type="derived_from", direction="out")})):
        raise EffectRefused("repair_admission_binding_changed")
    return row


def repair_episode_lineage(graph, *, goal, episode_id, repository_identity, brain_epoch,
                           actor="operator-brain", before_id=None):
    """Read native admitted Mission lineage under current owner authority; never allocate or launch."""
    from . import brain_delegation as delegation
    from . import approval_binding
    with graph.database.read_snapshot(graph.scope) as conn:
        _repair_grant(graph, repository_identity=repository_identity, brain_epoch=brain_epoch,
                      actor=actor, goal=goal, before_id=before_id)
        episodes = _repair_nodes(graph, "operator_brain.monitor_episode", creator=actor,
                                 episode_id=episode_id, before_id=before_id)
        if not episodes:
            raise EffectRefused("repair_episode_missing")
        origin = episodes[0]
        original_goal = graph.require(origin.payload["standing_intent_id"])
        _, decision, _ = _repair_grant(graph, repository_identity=repository_identity,
            brain_epoch=brain_epoch, actor=actor, goal=original_goal, before_id=origin.id)
        delegation._require_monitor_episode(graph, origin, decision, brain_epoch=brain_epoch, before_id=origin.id)
        records = _repair_nodes(graph, REPAIR_ADMISSION_KIND, before_id=before_id, **{"binding.episode_id": episode_id})
        for node in records:
            _repair_valid_admission(graph, conn, node, repository_identity=repository_identity, brain_epoch=brain_epoch, actor=actor)
        binding = delegation.monitor_episode_binding(graph, goal, origin.payload["source_event_id"],
            repository_identity=repository_identity, brain_epoch=brain_epoch,
            first_observation_id=origin.payload["first_observation_id"],
            now=approval_binding.parse_time(origin.created_at).timestamp())
        return {"binding": binding, "admissions": records,
                "mission_ids": sorted({node.payload["mission_id"] for node in records})}


def _repair_slot_state(graph, tx, admission, reservation, *, replacing_mission=None):
    """Only exact known no-launch/terminal evidence releases occupancy; silence cannot."""
    from .storage.node_reads import iter_select
    from .storage.pipeline_restart import require_settled
    payload = admission.payload
    if reservation["status"] == "aborted":
        receipts = list(iter_select(graph, "Receipt", payload={"effect": "launch_not_started",
            "reservation_id": payload["reservation_id"], "run": payload["run_id"], "mission": payload["mission_id"],
            "executor_entered": False, "epoch": payload["launch_epoch"]}, provenance={"creator": payload["principal"]}))
        if len(receipts) == 1:
            return "not_started"
    row = tx.conn.execute("SELECT m.state,p.status FROM missions m LEFT JOIN process_registry p ON "
        "p.workspace_id=m.workspace_id AND p.project_id=m.project_id AND p.run_node_id=%s "
        "WHERE m.workspace_id=%s AND m.project_id=%s AND m.id=%s",
        (payload["run_id"], graph.scope.workspace, graph.project, payload["mission_id"])).fetchone()
    terminal = row and (row["state"] in {"FAILED", "CANCELLED", "MERGED", "SUPERSEDED"}
                        or row["state"] == "APPROVED" and payload["mission_id"] == replacing_mission)
    if not terminal or row["status"] != "finished":
        return "active"
    require_settled(tx, payload["run_id"], mission_id=payload["mission_id"])
    intents = tx.produced_events(payload["run_id"], kind="verification.operation.intent")
    cleanups = tx.produced_events(payload["run_id"], kind="verification.operation.cleanup")
    if any(not any(done.payload.get("binding") == intent.payload.get("binding")
                   and done.payload.get("operation_id") == intent.payload.get("operation_id")
                   and done.payload.get("data", {}).get("confirmed_absent") is True for done in cleanups) for intent in intents):
        return "active"
    return "settled"


def admit_repair_launch(service, graph, reservation, *, repository_identity, brain_epoch=2, actor="operator-brain"):
    """Commit one native patch admission before a provider call; duplicate observation never owns dispatch."""
    from . import approval_binding, brain_delegation as delegation
    from .mission import mission_digest
    from .mission_contract import mission_contract
    from .storage.launch_reservations import epoch
    if graph.database.transaction_active:
        raise EffectRefused("repair_outer_transaction")
    mission = graph.require(reservation["mission_id"])
    source = _repair_source(graph, mission, actor=actor)
    if source is None:
        return None, True
    with graph.transaction() as tx:
        if not _enabled():
            raise EffectRefused("repair_disabled")
        if _repair_source(graph, mission, actor=actor) != source:
            raise EffectRefused("repair_lineage_changed")
        row = _repair_reservation(graph, tx.conn, reservation["reservation_id"])
        if (row["mission_id"] != mission.id or row["run_id"] != reservation["run_id"]
                or row["status"] != "reserved" or row["claim_status"] != "dispatched"
                or not row["lease_live"] or row["mission_state"] != "APPROVED"
                or row["mission_version"] != row["workflow_version"]
                or row["principal_id"] != graph.scope.principal or row["host_id"] != service.registry.host
                or row["epoch"] != epoch(tx.conn, graph.scope, graph.project)):
            raise EffectRefused("repair_reservation_changed")
        goal, decision, answer = _repair_grant(graph, repository_identity=repository_identity,
            brain_epoch=brain_epoch, actor=actor, mission=mission)
        contract = delegation._derived_contract(goal)
        declared = mission_contract(mission.payload)
        paths = declared.writable_paths
        scope_text = "## Evidence\n" + source[1].id + "\n## Writable paths\n" + ", ".join(paths)
        if (brain_trust.derived_idea_text_reason(scope_text, source[1].id, contract.derivation_paths)
                or declared.limits.max_files is None or not 1 <= declared.limits.max_files <= 6):
            raise EffectRefused("repair_scope_changed")
        approval = approval_binding.require_launch(graph, mission.id, dict(mission.payload), find=service._delivery_approval)
        binding = delegation.fresh_monitor_episode_binding(graph, goal, source[1],
            repository_identity=repository_identity, brain_epoch=brain_epoch)
        records = _repair_nodes(graph, REPAIR_ADMISSION_KIND, **{"binding.repository_identity": repository_identity})
        counted = 0
        witnesses = {}
        for node in records:
            prior = _repair_valid_admission(graph, tx.conn, node, repository_identity=repository_identity,
                                            brain_epoch=brain_epoch, actor=actor)
            if node.payload["reservation_id"] == row["reservation_id"]:
                return node, False
            state = _repair_slot_state(graph, tx, node, prior, replacing_mission=mission.id)
            if state == "active":
                raise EffectRefused("repair_episode_active")
            if node.payload["binding"]["monitor_key"] != binding["monitor_key"]:
                continue
            if node.payload["binding"]["episode_id"] != binding["episode_id"]:
                from .system_health import validate_repair_recurrence
                witness = validate_repair_recurrence(graph, prior_episode_id=node.payload["binding"]["episode_id"],
                        first_observation_id=binding["first_observation_id"], goal=goal,
                        repository_identity=repository_identity, brain_epoch=brain_epoch)
                if witness is None:
                    raise EffectRefused("repair_episode_anchor_changed")
                witnesses[witness.id] = witness.digest
                continue
            counted += state != "not_started"
        if counted >= REPAIR_PATCH_ATTEMPTS:
            raise EffectRefused("repair_attempts_exhausted")
        payload = {"kind": REPAIR_ADMISSION_KIND, "schema": REPAIR_ADMISSION_SCHEMA, "binding": binding,
            "episode_event_id": source[1].id, "derived_action_id": source[0].id,
            "mission_id": mission.id, "mission_digest": mission_digest(dict(mission.payload)),
            "run_id": row["run_id"], "reservation_id": row["reservation_id"], "host_id": str(row["host_id"]),
            "launch_epoch": row["epoch"], "workflow_version": row["workflow_version"],
            "principal": str(graph.scope.principal), "approval_answer_id": approval.id,
            "grant": _repair_grant_record(goal, decision, answer), "recurrence_witnesses": witnesses}
        node = tx.put_node("Event", payload, {"creator": REPAIR_ADMISSION_ACTOR})
        for identity in sorted(_repair_links(payload)):
            tx.put_edge(node.id, identity, "derived_from")
        return node, True


@dataclass
class Candidate:
    """One mechanical action the pass may take, with the facts it read."""

    step: str
    target_key: str
    proposal: dict
    observed: dict


@dataclass
class Evidence:
    """Authority prepared before the lock; the lock only compares it."""

    trust: dict
    grant: dict | None = None
    scope: dict = field(default_factory=dict)
    tracked: frozenset = frozenset()
    position: int | None = None


def run_pass(brain, state: Mapping, world_digest: str | None) -> dict | None:
    """Run one progress pass. Never raises; a fault is reported, not fatal."""
    if getattr(brain, "role", None) != "operator":
        return None
    try:
        return _run(brain, state, world_digest)
    except Exception as exc:
        _log_failure("brain.progress_pass_failed", exc)
        return {"status": "error", "code": "brain.progress_pass_failed",
                "error_type": type(exc).__name__, "actions": [], "skipped": []}


def _safe_code(value) -> str | None:
    """A stable machine code, or nothing; free text never passes."""
    return value if isinstance(value, str) and _SAFE_CODE.match(value) else None


def failure_locations(exc: BaseException, limit: int = 6) -> str:
    """Where an exception was raised, as file:line:function; never its message."""
    return "; ".join(f"{Path(frame.filename).name}:{frame.lineno}:{frame.name}"
                     for frame in traceback.extract_tb(exc.__traceback__)[-limit:])


def _log_failure(code: str, exc: BaseException) -> None:
    """One diagnostic line: code, exception type and code locations only."""
    print(f"{code}: {type(exc).__name__} at {failure_locations(exc)}", file=sys.stderr)


def repair_observation(brain, goal, *, repository_identity=None):
    """Read the selected product failure. Sensing never allocates an episode."""
    from . import brain_delegation as delegation, system_health
    from .brain import BRAIN_EPOCH
    from .storage.node_reads import select
    from .goal_contract import parse_goal_contract
    if not _native(brain.graph) or not parse_goal_contract(goal.payload.get("statement")).repair_monitors:
        return None
    episodes = _repair_nodes(brain.graph, "operator_brain.monitor_episode", creator=brain.actor,
                             standing_intent_id=goal.id)
    result = (_episode_progress(brain, goal, episodes[-1].payload, episodes[-1]) if episodes else
              {"stage": "observed", "status": "unavailable", "blocker": None})
    identities = {node.payload["repository_identity"] for node in delegation._grant_decisions(
        brain.graph, actor=brain.actor, goal_id=goal.id)}
    if repository_identity is None and len(identities) != 1:
        return ({**result, "stage": "blocked", "blocker": "repair_authority_unavailable"}
                if episodes else result)
    identity = repository_identity if repository_identity is not None else identities.pop()
    if episodes:
        try:
            _repair_grant(brain.graph, goal=goal, repository_identity=identity,
                          brain_epoch=BRAIN_EPOCH, actor=brain.actor)
        except EffectRefused as exc:
            return {**result, "stage": "blocked", "blocker": exc.reason}
    latest = select(brain.graph, "Event", payload={"kind": system_health.PRODUCT_READING_KIND,
        "repository_identity": identity, "reading.condition": "front_door"},
        provenance={"creator": system_health.PRODUCT_READING_PRODUCER}, limit=1)
    if not latest:
        return result
    source = latest[0]
    reading = source.payload["reading"]
    trusted = system_health.trusted_product_reading(brain.graph, source.id,
        project=str(brain.graph.project), repository_identity=identity, status=reading["status"])
    if trusted is None:
        return result
    if reading["status"] == "healthy":
        if not episodes:
            return {"stage": "observed", "blocker": None, "condition": "front_door", "status": "healthy"}
        outcome = system_health.technical_outcome(brain.graph, goal=goal,
            episode_id=episodes[-1].payload["episode_id"], repository_identity=identity, brain_epoch=BRAIN_EPOCH)
        if outcome["status"] == "not_yet_merged":
            return result
        return {**outcome, "stage": ("resolved" if outcome["status"] == "technically_resolved_awaiting_owner"
                                    else "blocked" if outcome["status"] == "blocked" else "checking_live_behavior")}
    try:
        _repair_grant(brain.graph, goal=goal, repository_identity=identity,
                      brain_epoch=BRAIN_EPOCH, actor=brain.actor)
        prior = _repair_nodes(brain.graph, "operator_brain.monitor_episode", creator=brain.actor,
            repository_identity=identity, condition=reading["condition"],
            target_version=delegation._monitor_target_version(reading))
        recurrence = system_health.validate_repair_recurrence(brain.graph, prior[-1].payload["episode_id"],
            source.id, goal, identity, BRAIN_EPOCH) if prior else None
        binding = delegation.monitor_episode_binding(brain.graph, goal, source.id,
            repository_identity=identity, brain_epoch=BRAIN_EPOCH,
            first_observation_id=prior[-1].payload["first_observation_id"] if prior and recurrence is None else None)
    except (delegation.DelegationError, EffectRefused) as exc:
        return ({**result, "stage": "blocked",
                 "blocker": exc.code if isinstance(exc, delegation.DelegationError) else exc.reason}
                if episodes else result)
    evidence = next((node for node in prior if node.payload.get("standing_intent_id") == goal.id
                     and node.payload["episode_id"] == binding["episode_id"]), None)
    result = _episode_progress(brain, goal, binding, evidence)
    if recurrence is not None:
        result["recurrence_witness_id"] = recurrence.id
    return result


def _episode_progress(brain, goal, binding, evidence):
    """Retained execution progress does not disappear during a probe gap."""
    from .storage.node_reads import select
    actions = select(brain.graph, "Event", payload={"kind": brain_trust.ACTION_EVENT_KIND,
        "action": "submit_idea", "target.evidence_id": evidence.id, "status": "success"},
        provenance={"creator": brain.actor}, limit=1) if evidence else []
    stage = "planning" if actions else "diagnosing" if evidence else "observed"
    result = {"stage": stage, "blocker": None, "binding": binding,
              "episode_id": binding["episode_id"], "evidence_id": evidence.id if evidence else None}
    blocked = _repair_nodes(brain.graph, "operator_brain.repair_blocked", creator=brain.actor,
        standing_intent_id=goal.id, episode_id=binding["episode_id"])
    if blocked and not actions:
        return {**result, "stage": "blocked", "blocker": "diagnosis_returned_no_repair"}
    if evidence:
        from .projections import canonical_mission_rows
        scope = brain._goal_scope(goal)
        repairs = []
        for identity in scope["missions"] | scope["planned_missions"]:
            mission = brain.graph.require(identity)
            try:
                origin = _repair_source(brain.graph, mission, actor=brain.actor)
            except EffectRefused as exc:
                return {**result, "stage": "blocked", "blocker": exc.reason, "mission_id": mission.id}
            if origin is not None and origin[1].payload["episode_id"] == binding["episode_id"]:
                repairs.extend(canonical_mission_rows(brain.graph, mission_id=identity))
        active = [row for row in repairs if row["state"] in IN_FLIGHT_STATES]
        if len(active) > 1:
            return {**result, "stage": "blocked", "blocker": "multiple_active_repairs"}
        if repairs:
            row = active[0] if active else max(repairs, key=lambda row: row["mission_id"])
            stage = {"RUNNING": "running", "VERIFYING": "verifying", "REVIEWING": "verifying",
                     "MERGED": "checking_live_behavior", "FAILED": "blocked",
                     "WAITING": "blocked", "RECOMPOSE_BLOCKED": "blocked"}.get(row["state"], "planning")
            result.update(stage=stage, mission_id=row["mission_id"],
                          blocker="mission_" + row["state"].lower() if stage == "blocked" else None)
    return result


def repair_progress(observation):
    """Only semantic changes schedule judgment; refreshed probe clocks do not."""
    if observation is None:
        return None
    binding = observation.get("binding") or {}
    return {key: observation.get(key) for key in ("stage", "blocker", "status", "evidence_id",
            "episode_id", "mission_id", "merge_commit", "deploy_receipt_id")} | {
                key: binding.get(key) for key in ("monitor_key", "episode_id") if key in binding}


def record_repair_judgment(brain, observed, results):
    """A completed diagnosis that only reports cannot silently remain in progress."""
    if (not observed or observed.get("stage") != "diagnosing"
            or any(row.get("status") == "awaiting_human" for row in results)):
        return
    goal = brain._active_intent_node()
    if goal is None or brain._authority_refusal(goal.id) is not None:
        return
    identity = brain._repository_identity()
    with brain.graph.transaction():
        current = repair_observation(brain, goal, repository_identity=identity)
        # A successful evidence-bound submission has already changed this
        # episode to planning. Every other completed diagnosing turn needs a
        # visible blocker, including an empty batch or a refused proposal.
        if (current.get("stage") != "diagnosing" or current.get("evidence_id") != observed.get("evidence_id")):
            return
        node = brain._event("operator_brain.repair_blocked", {"standing_intent_id": goal.id,
            "episode_id": current["episode_id"], "reason": "diagnosis_returned_no_repair",
            "action_event_ids": [row["event_id"] for row in results if row.get("event_id")]}, current["evidence_id"])
        for row in results:
            if row.get("event_id"):
                brain.graph.put_edge(node.id, row["event_id"], "derived_from")


def _retain_repair_episode(brain, goal):
    """Allocate once in the existing command phase, under the native writer lock."""
    from . import system_health
    from .brain import BRAIN_EPOCH
    from .goal_contract import parse_goal_contract
    if not _native(brain.graph) or not parse_goal_contract(goal.payload.get("statement")).repair_monitors:
        return
    if not _enabled() or brain._active_intent_node() != goal:
        return
    identity = brain._repository_identity()
    current = repair_observation(brain, goal, repository_identity=identity)
    if current is None:
        return
    if current.get("stage") == "checking_live_behavior":
        refreshed = system_health.refresh_repair_deployment(brain.service, goal=goal,
            episode_id=current["episode_id"], repository_identity=identity, brain_epoch=BRAIN_EPOCH)
        if refreshed["status"] == "technically_resolved_awaiting_owner":
            retained = system_health.retain_repair_outcome(brain.service, goal=goal,
                episode_id=current["episode_id"], repository_identity=identity, brain_epoch=BRAIN_EPOCH)
            if retained["status"] != "blocked":
                return {"step": "observe_deployment", "target_key": current["episode_id"], "status": "acted"}
            refreshed = retained
        if refreshed["status"] == "blocked":
            current = {**current, **refreshed, "stage": "blocked"}
    if current.get("stage") == "resolved":
        retained = system_health.retain_repair_outcome(brain.service, goal=goal,
            episode_id=current["episode_id"], repository_identity=identity, brain_epoch=BRAIN_EPOCH)
        if retained["status"] == "blocked":
            current = {**current, **retained, "stage": "blocked"}
    if brain._active_intent_node() != goal:
        return
    attention_source = "repair:" + goal.id
    if current.get("stage") != "blocked":
        for card in system_health.cards(brain.graph, system_health.OPERATOR_ATTENTION):
            if card.payload.get("source") == attention_source and not system_health.answered(brain.graph, card):
                system_health.withdraw(brain.graph, card, "recovered: the repair blocker cleared")
    if current.get("stage") == "resolved":
        return
    if current.get("stage") == "blocked" and current.get("episode_id"):
        from .ids import content_digest
        episode = content_digest({"goal": goal.id, "goal_digest": goal.digest,
                                  "blocker": current["blocker"]}).split(":")[-1]
        key = "repair_blocked@" + episode
        if not any(card.payload.get("episode") == key for card in
                   system_health.cards(brain.graph, system_health.OPERATOR_ATTENTION)):
            system_health.page_condition(brain.service, "repair_blocked", episode=episode,
                source=attention_source, title="Automatic repair is blocked",
                message=f"Review the repair Goal and evidence: {current['blocker']}. "
                        f"Evidence: {current.get('episode_id') or goal.id}. "
                        "Safe default: keep the repair stopped. Changing authority without checking the evidence "
                        "could launch an out-of-scope repair. Return to the active Brain Goal after resolving this reason.",
                no_action_reason=current["blocker"])
        return {"step": "observe_deployment", "target_key": current["episode_id"],
                "status": "blocked", "refusal": current["blocker"]}
    if current.get("stage") != "observed" or not current.get("binding"):
        return
    with brain.graph.transaction():
        if not _enabled() or brain._active_intent_node() != goal:
            return
        fresh = repair_observation(brain, goal, repository_identity=identity)
        if (fresh.get("stage") != "observed" or fresh.get("binding") != current["binding"]):
            return
        node = brain._event("operator_brain.monitor_episode", {**fresh["binding"],
            "summary": "The front-door product check failed. Diagnose one repair within the Goal's paths."}, goal.id)
        brain.graph.put_edge(node.id, fresh["binding"]["source_event_id"], "derived_from")
        if fresh.get("recurrence_witness_id"):
            brain.graph.put_edge(node.id, fresh["recurrence_witness_id"], "derived_from")
        return {"step": "observe_repair", "target_key": node.id, "status": "acted"}


def _enabled() -> bool:
    return policy_mod.get_bool("brain.enabled")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _native(graph) -> bool:
    return hasattr(graph, "database")


def _run(brain, state, world_digest):
    if not _enabled():
        return {"status": "inactive", "reason": "brain_disabled"}
    goal = brain._active_intent_node()
    if goal is None:
        return {"status": "inactive", "reason": "no_active_goal"}
    if brain._authority_refusal(goal.id) is not None:
        return {"status": "inactive", "reason": "goal_authority_moved"}
    if not isinstance(world_digest, str) or not world_digest:
        return {"status": "inactive", "reason": "world_unobserved"}
    run = _Pass(brain, goal, state, world_digest)
    observed = _retain_repair_episode(brain, goal)
    if observed:
        if observed["status"] == "blocked":
            run.skip(observed["step"], observed["target_key"], observed["refusal"])
        else:
            run.actions.append(observed)
    # Observe live jobs and the journal position before any scope is read.
    run.tracked = run.tracked_jobs()
    # Reconcile first: an unknown outcome blocks planning of its Idea. Its
    # Idea or conversation family is then left alone until the next tick.
    for candidate in run.reconcile_candidates():
        run.consider(candidate)
    for candidate in run.reply_candidates():
        run.consider(candidate)
    for candidate in run.approval_candidates():
        run.consider(candidate)
    for candidate in run.repair_candidates():
        run.consider(candidate)
    run.resume_approved_repairs()
    run.fill_capacity()
    acted = any(row.get("status") == "acted" for row in run.actions)
    return {"status": "acted" if acted else "idle",
            "actions": run.actions, "skipped": run.skipped,
            "release_drain": run.release_drain}


def _events(brain, kind, limit=20, **equals):
    return brain.graph.events_with_kind_prefix(
        kind_prefix=kind, payload_equals={"kind": kind, **equals},
        creator=brain.actor, limit=limit)


def _created(node) -> datetime:
    try:
        created = datetime.fromisoformat(str(node.created_at).replace("Z", "+00:00"))
    except ValueError:
        return datetime.min.replace(tzinfo=timezone.utc)
    return created if created.tzinfo else created.replace(tzinfo=timezone.utc)


def claim_state(brain, target_key: str):
    """``(state, open_claim, attempts)`` for one target, from durable facts.

    States: ``free``; ``effect_accepted`` (never act again); ``claim_pending``
    (a recent claim has no effect yet); ``claim_stale`` (an old claim has no
    effect and must be reconciled); ``attempts_exhausted``. A claim released
    by a precondition refusal is not an attempt.
    """
    claims = _events(brain, CLAIM_KIND, target_key=target_key)
    if not claims:
        return "free", None, 0
    if _events(brain, EFFECT_KIND, limit=1, target_key=target_key):
        return "effect_accepted", None, len(claims)
    released = sorted(_events(brain, RELEASE_KIND, target_key=target_key),
                      key=lambda node: node.id, reverse=True)
    releases = {node.payload.get("claim_id"): node.payload.get("attempt") is not False
                for node in released}
    attempts = sum(1 for claim in claims if releases.get(claim.id, True))
    pending = [claim for claim in claims if claim.id not in releases]
    if pending:
        claim = max(pending, key=lambda node: node.id)
        stale = (_now() - _created(claim)).total_seconds() >= STALE_CLAIM_SECONDS
        return ("claim_stale" if stale else "claim_pending"), claim, attempts
    if attempts >= CLAIM_ATTEMPTS:
        return "attempts_exhausted", None, attempts
    refusals = 0
    for node in released:
        if node.payload.get("attempt") is not False:
            break
        refusals += 1
    if refusals:
        wait = min(REFUSAL_BACKOFF_CAP_SECONDS, REFUSAL_BACKOFF_SECONDS * 2 ** (refusals - 1))
        if (_now() - _created(released[0])).total_seconds() < wait:
            return "refusal_backoff", None, attempts
    return "free", None, attempts


class _Pass:
    def __init__(self, brain, goal, state, world_digest):
        self.brain, self.goal, self.state = brain, goal, state
        self.world_digest = world_digest
        self.actions: list[dict] = []
        self.skipped: list[dict] = []
        #: Idea and conversation ids whose planning outcome is being
        #: reconciled; nothing else acts on them in this tick.
        self.reconciling: set[str] = set()
        self._scope = None
        self._breakers: dict | None = None
        #: Journal position read with the live job ids, before the scope.
        self.observed_position: int | None = None
        self.tracked: frozenset = frozenset()
        self.release_drain = core_release.release_drain()

    def draining_release(self, step, target):
        if not self.release_drain["active"]:
            return False
        self.skip(step, target, "release_drain", self.release_drain)
        return True

    # -- candidates -----------------------------------------------------
    def unknown_outcomes(self):
        """``(job id, association id, version)`` for scoped unknown outcomes.

        Read from storage, not the board: the board shows only the newest
        jobs and hides finished ones after a day.
        """
        if _native(self.brain.graph):
            from .storage.effect_guard import unknown_outcome_jobs
            return [(row["id"], row["association_id"], row["version"]) for row in
                    unknown_outcome_jobs(self.brain.graph,
                                         association_ids=self.capacity_scope()["associations"],
                                         job_kinds=PLANNING_JOB_KINDS, error_code=UNKNOWN_OUTCOME)]
        rows = []
        for row in self.state.get("planning_jobs") or []:
            if (row.get("kind") not in PLANNING_JOB_KINDS
                    or (row.get("error") or {}).get("code") != UNKNOWN_OUTCOME
                    or not row.get("job_id")):
                continue
            job = self.brain.jobs.get(str(row["job_id"])) if self.brain.jobs is not None else None
            usable = isinstance(job, Mapping) and _unknown_outcome(job)
            rows.append((str(row["job_id"]), (row.get("association") or {}).get("id"),
                         job.get("version") if usable else None))
        return rows

    def reconcile_candidates(self):
        for job_id, association_id, version in self.unknown_outcomes():
            self.exclude(association_id)
            if type(version) is not int:
                self.skip(STEP_RECONCILE, f"reconcile:{job_id}", "job_unavailable")
                continue
            yield Candidate(
                STEP_RECONCILE, f"reconcile:{job_id}:{version}",
                {"action": "reconcile_planning",
                 "target": {"job_id": job_id, "expected_version": version},
                 "rationale": ("Progress pass: the planning worker ended with an unknown "
                               "outcome; settle it at its exact version without replaying work."),
                 "ask_first": False},
                {"job_id": job_id, "version": version})

    def exclude(self, node_id):
        """Hold back the whole Idea or conversation family of one job."""
        node = self.brain.graph.get(str(node_id or "")) if node_id else None
        if node is None:
            return
        self.reconciling.add(node.id)
        if node.type == "Idea":
            self.reconciling |= self.brain._idea_family_ids(node)
        elif node.type == "Conversation":
            self.reconciling.add(self.brain.graph.head_of(node.id).id)

    def reply_candidates(self):
        diagnoses = {
            str(entry.get("mission_id")): entry
            for entry in self.state.get("recovery_diagnoses") or []
            if entry.get("failure_class") == "overseer_rejection"
            and entry.get("disposition") == "revised_reply"}
        for row in self.state.get("missions") or []:
            mission_id = str(row.get("mission_id") or "")
            diagnosis = diagnoses.get(mission_id)
            if row.get("state") != "FAILED" or diagnosis is None:
                continue
            key = f"reply:{mission_id}"
            hint = self.brain.service.recovery_hint(mission_id) or {}
            if hint.get("recommended_action") != "replan":
                self.skip(STEP_REPLY, key, "recovery_not_replan",
                          {"recommended_action": hint.get("recommended_action")})
                continue
            evidence = diagnosis.get("evidence") or {}
            conversation_id = row.get("conversation_id") or evidence.get("conversation_id")
            version = row.get("version")
            if not conversation_id or not isinstance(version, str):
                self.skip(STEP_REPLY, key, "conversation_missing")
                continue
            if str(conversation_id) in self.reconciling:
                self.skip(STEP_REPLY, key, "reconciling_this_tick")
                continue
            from .brain_delegation import corrective_evidence
            facts = corrective_evidence(self.brain.graph, mission_id, run_id=evidence.get("run_id"))
            if facts is None or facts["candidate"] is None:
                self.skip(STEP_REPLY, key, "candidate_not_retained")
                continue
            message = corrective_message(self.brain, mission_id, diagnosis)
            yield Candidate(
                STEP_REPLY, key,
                {"action": "reply",
                 "target": {"conversation_id": str(conversation_id), "message": message},
                 "rationale": ("Progress pass: the binding review blocked this Build and its "
                               "recovery hint recommends a replan; send the recorded findings."),
                 "ask_first": False, "spec_correction": True, "mission_id": mission_id,
                 "mission_version": version, "world_digest": self.world_digest},
                {"mission_id": mission_id, "mission_version": version,
                 "conversation_id": str(conversation_id)})

    def approval_candidates(self):
        """Approve ready ordinary work using its existing exact Goal grant."""
        if self.draining_release(STEP_APPROVE, "approval_candidates"):
            return
        from .brain import _low_success_shape
        if not _native(self.brain.graph):
            return
        for row in self.state.get("missions") or []:
            if row.get("state") != "SPEC_READY":
                continue
            readiness = row.get("spec_readiness") or {}
            if (readiness.get("ready") is not True
                    or row.get("planning_continuation") or any(
                        self.card_blocks_approval(decision, row)
                        for decision in self.state.get("open_decisions") or [])):
                continue
            mission = self.brain.graph.require(row["mission_id"])
            try:
                if _repair_source(self.brain.graph, mission, actor=self.brain.actor) is not None:
                    continue
            except EffectRefused as exc:
                self.skip(STEP_APPROVE, f"approve:{mission.id}", exc.reason)
                continue
            yield Candidate(STEP_APPROVE, f"approve:{mission.id}:{row['version']}", {
                "action": "approve", "target": {"mission_id": mission.id},
                "rationale": "Approve the ready Build under its existing Goal delegation.",
                "ask_first": False, "advance_after_approval": True,
                "mission_id": mission.id, "mission_version": row["version"],
                "world_digest": self.world_digest,
                **({"spec_shape_rationale": QUICK_PASS_SHAPE_RATIONALE}
                   if _low_success_shape(readiness) else {})},
                {"mission_id": mission.id, "mission_version": row["version"]})

    def card_blocks_approval(self, decision, row=None) -> bool:
        """An open card holds approvals unless ceremonial or older than the grant.

        The cutoff is the owner's Answer to the Goal's validated delegation
        grant: a card opened before the owner delegated was already in view
        when the owner chose to delegate. Missing evidence keeps the block.
        A Brain ask that names its Build or conversation holds only ``row``s
        that match it.
        """
        if decision.get("kind") in NON_BLOCKING_CARD_KINDS:
            return False
        named = self._ask_targets(decision)
        if row is not None and named and not named & self._heads(
                row.get("mission_id"), row.get("conversation_id")):
            return False
        cutoff = self.grant_answered_at()
        card = self.brain.graph.get(str(decision.get("decision_id") or ""))
        if cutoff is None or card is None or card.type != "Decision":
            return True
        created = _created(card)
        return created == datetime.min.replace(tzinfo=timezone.utc) or created >= cutoff

    def _ask_targets(self, decision) -> set[str]:
        """Build and conversation ids a Brain ask names; empty for other cards."""
        if decision.get("kind") not in BRAIN_ASK_KINDS:
            return set()
        target = decision.get("target") if isinstance(decision.get("target"), dict) else {}
        return self._heads(decision.get("mission_id"), target.get("mission_id"),
                           target.get("conversation_id"))

    def _heads(self, *node_ids) -> set[str]:
        """Newest version of each id; an unknown id stands for itself."""
        heads = set()
        for node_id in filter(None, node_ids):
            try:
                heads.add(self.brain.graph.head_of(str(node_id)).id)
            except (GraphError, KeyError):
                heads.add(str(node_id))
        return heads

    def grant_answered_at(self) -> datetime | None:
        """Owner Answer time of the Goal's validated mission-approval grant."""
        if hasattr(self, "_grant_answered_at"):
            return self._grant_answered_at
        from . import brain_delegation as delegation
        from .brain import BRAIN_EPOCH
        times = []
        try:
            identity = self.brain._repository_identity()
            for candidate in delegation._grant_decisions(
                    self.brain.graph, actor=self.brain.actor, goal_id=self.goal.id,
                    repository_identity=identity):
                try:
                    _, _, goal_id, answer = delegation._require_grant(
                        self.brain.graph, {"decision_id": candidate.id},
                        action_class=brain_trust.CLASS_MISSION_APPROVAL,
                        repository_identity=identity, brain_epoch=BRAIN_EPOCH,
                        actor=self.brain.actor)
                except delegation.DelegationError:
                    continue
                answered = _created(answer)
                if goal_id == self.goal.id and answered != datetime.min.replace(tzinfo=timezone.utc):
                    times.append(answered)
        except Exception:
            times = []
        self._grant_answered_at = min(times) if times else None
        return self._grant_answered_at

    def repair_candidates(self):
        """Advance only an audited monitor repair's accepted plan, never invent one."""
        if self.draining_release(STEP_REPAIR, "repair_candidates"):
            return
        from . import brain_delegation as delegation
        from .brain import BRAIN_EPOCH
        from .brain_recovery import automatic_proposal
        for row in self.state.get("missions") or []:
            mission = self.brain.graph.require(row["mission_id"])
            key = f"repair:{mission.id}:{row.get('version')}"
            try:
                source = _repair_source(self.brain.graph, mission, actor=self.brain.actor) if _native(self.brain.graph) else None
                if source is None:
                    continue
                delegation.fresh_monitor_episode_binding(self.brain.graph, self.goal, source[1],
                    repository_identity=self.brain._repository_identity(), brain_epoch=BRAIN_EPOCH)
            except EffectRefused as exc:
                self.skip(STEP_REPAIR, key, exc.reason)
                continue
            except delegation.DelegationError as exc:
                reason = ("waiting_product_observation" if exc.code == "brain.delegation.monitor_source_invalid"
                          else "repair_evidence_unavailable")
                self.skip(STEP_REPAIR, key, reason, {"code": exc.code})
                continue
            action = {"SPEC_READY": "approve"}.get(row.get("state"))
            extra = {}
            if row.get("state") in {"FAILED", "RECOVERY_REQUIRED"}:
                diagnosis = next((entry for entry in self.state.get("recovery_diagnoses") or []
                                  if entry.get("mission_id") == mission.id and automatic_proposal(entry)), None)
                if diagnosis is not None and self.brain._authority_refusal(self.goal.id) is None:
                    diagnosis = self.brain._materialize_recovery_diagnoses([diagnosis])[0]
                    action = automatic_proposal(diagnosis)["action"]
                    extra = {"recovery_mission_id": mission.id,
                        "recovery_disposition": diagnosis["disposition"],
                        "recovery_failure_class": diagnosis["failure_class"],
                        "recovery_diagnosis_digest": diagnosis["digest"],
                        "recovery_diagnosis_id": diagnosis["event_id"],
                        "recovery_diagnosis": {key: value for key, value in diagnosis.items() if key != "event_id"}}
            if action is None:
                continue
            yield Candidate(STEP_REPAIR, f"{key}:{action}", {
                "action": action, "target": {"mission_id": mission.id},
                "rationale": "Advance the existing evidence-bound repair under its current Goal delegation.",
                "ask_first": False, "mission_id": mission.id,
                **({"advance_after_approval": True} if action == "approve" else {}),
                "mission_version": row["version"], "world_digest": self.world_digest},
                {"mission_id": mission.id, "mission_version": row["version"], "trust_context": extra})

    def resume_approved_repairs(self):
        """Resume the same approved launch as dispatch_queued, within this Goal only."""
        if self.draining_release(STEP_REPAIR, "resume_approved_repairs"):
            return
        from . import brain_delegation as delegation
        from .brain import BRAIN_EPOCH
        from .errors import ServiceError
        from .storage.database import StorageError
        identity = None
        for row in self.state.get("missions") or []:
            if row.get("state") != "APPROVED" or not _native(self.brain.graph):
                continue
            mission = self.brain.graph.require(row["mission_id"])
            try:
                source = _repair_source(self.brain.graph, mission, actor=self.brain.actor)
                if source is None:
                    continue
                identity = identity or self.brain._repository_identity()
                _repair_grant(self.brain.graph, goal=self.goal, mission=mission,
                    repository_identity=identity, brain_epoch=BRAIN_EPOCH, actor=self.brain.actor)
                delegation.fresh_monitor_episode_binding(self.brain.graph, self.goal, source[1],
                    repository_identity=identity, brain_epoch=BRAIN_EPOCH)
                # The existing service checks the actual approval Answer and
                # owns durable launch identity. Its unconditional native guard
                # checks repair authority again after any queued wait.
                result = self.brain.service.start_run(mission_id=mission.id)
            except EffectRefused as exc:
                self.skip(STEP_REPAIR, f"resume:{mission.id}", exc.reason)
                continue
            except delegation.DelegationError as exc:
                reason = ("waiting_product_observation" if exc.code == "brain.delegation.monitor_source_invalid"
                          else "repair_launch_refused")
                self.skip(STEP_REPAIR, f"resume:{mission.id}", reason)
                continue
            except (StorageError, ServiceError):
                self.skip(STEP_REPAIR, f"resume:{mission.id}", "repair_launch_refused")
                continue
            self.actions.append({"step": STEP_REPAIR, "target_key": f"resume:{mission.id}",
                                 "status": "acted", "state": result.get("state")})

    def fill_capacity(self):
        if self.draining_release(STEP_PLAN, "capacity"):
            return
        capacity = policy_mod.get_int("admission.max_concurrent_per_repo")
        # Jobs live before the scope was read: one that finishes before the
        # count still holds its slot even though its new Mission is not in
        # the scope.
        tracked = self.tracked
        in_flight, busy = self.occupancy(tracked)
        free = capacity - in_flight
        if free <= 0:
            self.skip(STEP_PLAN, "capacity", "capacity_full",
                      {"capacity": capacity, "in_flight": in_flight})
            return
        engine = None
        for target in self.state.get("assignment_targets") or []:
            if free <= 0:
                break
            idea_id = str(target.get("id") or "")
            if (target.get("type") != "Idea" or target.get("status") != "queued"
                    or idea_id in busy):
                continue
            if idea_id in self.reconciling:
                self.skip(STEP_PLAN, f"plan:{idea_id}", "reconciling_this_tick")
                continue
            node = self.brain.graph.get(idea_id)
            if node is None:
                continue
            engine = engine or _planning_engine(self.brain)
            if (breaker := self.planning_breaker(engine)) is not None:
                self.skip(STEP_PLAN, f"engine:{engine}", "dependency_open", breaker)
                break
            candidate = Candidate(
                STEP_PLAN, f"plan:{idea_id}",
                {"action": "plan_queued",
                 "target": {"idea_id": idea_id, "engine": engine},
                 "rationale": ("Progress pass: the goal has free mission capacity and this "
                               "is the next queued Idea in its ordered target list."),
                 "ask_first": False},
                {"idea_id": idea_id, "idea_digest": node.digest})
            status = self.consider(candidate, tracked=tracked)
            if status == "acted":
                free -= 1
            elif self.actions and self.actions[-1].get("refusal") in {
                    "capacity_full", "planning_finished_after_observation"}:
                break  # Occupancy changed after the observation; recount next tick.

    def planning_breaker(self, engine: str) -> dict | None:
        """The open planning breaker for ``engine``, read once per pass (plan A4)."""
        from . import planning_breaker
        if self._breakers is None:
            jobs = (self.brain.jobs.snapshot()
                    if planning_breaker.enabled() and self.brain.jobs is not None else [])
            self._breakers = planning_breaker.open_breakers(jobs, now=_now().timestamp())
        return self._breakers.get(engine)

    # -- capacity -------------------------------------------------------
    def capacity_scope(self) -> dict:
        """The goal's Mission and job association ids, read once per pass."""
        if self._scope is None:
            scope = self.brain._goal_scope(self.goal)
            missions = set(scope["missions"]) | set(scope["planned_missions"]) | {
                str(row.get("mission_id")) for row in self.state.get("missions") or []
                if row.get("mission_id")}
            self._scope = {"missions": missions, "associations": (
                missions | set(scope["ideas"]) | set(scope["conversations"]))}
        return self._scope

    def tracked_jobs(self) -> frozenset:
        """Ids of every live job in the project, read before the scope.

        Also records the journal position read with them, so acceptance can
        tell whether any planning job finished after this observation.
        """
        if _native(self.brain.graph):
            from .storage.effect_guard import live_jobs
            live, self.observed_position = live_jobs(
                self.brain.graph, job_statuses=LIVE_JOB_STATUSES)
            return frozenset(live)
        jobs = self.brain.jobs.snapshot() if self.brain.jobs is not None else []
        return frozenset(str(job.get("job_id")) for job in jobs
                         if job.get("status") in LIVE_JOB_STATUSES)

    def occupancy(self, tracked=frozenset()):
        """``(in_flight, live Idea ids)`` for this goal."""
        scope = self.capacity_scope()
        if _native(self.brain.graph):
            from .storage.effect_guard import goal_occupancy
            return goal_occupancy(
                self.brain.graph, mission_ids=scope["missions"],
                association_ids=scope["associations"], mission_states=IN_FLIGHT_STATES,
                job_statuses=LIVE_JOB_STATUSES, tracked_job_ids=tracked)
        # The SQLite graph keeps no job table; read the same facts directly.
        missions = sum(1 for row in self.brain.service.list_missions(
                           states=tuple(sorted(IN_FLIGHT_STATES)), include_recovery_hint=False)
                       if str(row.get("mission_id")) in scope["missions"])
        jobs = self.brain.jobs.snapshot() if self.brain.jobs is not None else []
        held = [job for job in jobs
                if str((job.get("association") or {}).get("id")) in scope["associations"]
                and (job.get("status") in LIVE_JOB_STATUSES
                     or (job.get("status") == "done" and str(job.get("job_id")) in tracked))]
        live = {str((job.get("association") or {}).get("id")) for job in held
                if job.get("status") in LIVE_JOB_STATUSES}
        return missions + len(held), live

    def plan_attempts(self, idea) -> int:
        """Real planning attempts for this Idea's family under this goal.

        Delivered plans leave the remaining scope its planning budget. The
        exemption follows each claim's own result, never the whole family.
        """
        from . import brain_delegation, idea_requirements
        graph = self.brain.graph
        family = self.brain._idea_family_ids(idea) or {idea.id}
        claims = _events(self.brain, CLAIM_KIND, limit=500, step=STEP_PLAN,
                         standing_intent_id=self.goal.id)
        refused = {node.payload.get("claim_id") for node in _events(
            self.brain, RELEASE_KIND, limit=500, step=STEP_PLAN,
            standing_intent_id=self.goal.id) if node.payload.get("attempt") is False}
        counted = [claim for claim in claims if claim.id not in refused
                   and (claim.payload.get("observed") or {}).get("idea_id") in family]
        if counted:
            delivered = brain_delegation._merged_mission_ids(graph)
            delivered.update(node.payload.get("delivery_source_mission")
                             for identity in family if (node := graph.get(identity)) is not None
                             and idea_requirements.ledger(dict(node.payload))[1])
            counted = [claim for claim in counted if not self.plan_delivered(claim, delivered)]
        lost = sum(1 for claim in counted if self.lost_to_platform(claim))
        return len(counted) - lost + max(0, lost - PLATFORM_LOSS_ALLOWANCE)

    def plan_delivered(self, claim, delivered) -> bool:
        """Resolve only the Mission produced by this claim's bound planning effect."""
        from . import brain_delegation
        effect = _events(self.brain, EFFECT_KIND, limit=1, claim_id=claim.id)
        if not effect:
            return False
        graph = self.brain.graph
        identity = effect[0].payload.get("effect_id")
        action = graph.get(identity) if effect[0].payload.get("effect") == "brain.action" else None
        if action is not None:
            mission_id = brain_delegation.plan_action_mission_id(graph, action)
        else:
            result = {"job_id": identity}
            idea_id = (claim.payload.get("observed") or {}).get("idea_id")
            if _native(graph):
                from .storage.brain_planning import plan_result
                mission_id = plan_result(graph, result, idea_id=idea_id)
            else:
                with graph.lock:
                    mission_id = brain_delegation.plan_result_mission_id(
                        graph.operational(), result, idea_id=idea_id)
        return mission_id is not None and mission_id in delivered

    def lost_to_platform(self, claim) -> bool:
        """Whether the plan job this claim started ended on a transient platform failure."""
        from .planning_retry_transient import transient_code
        effect = _events(self.brain, EFFECT_KIND, limit=1, claim_id=claim.id)
        if not effect or self.brain.jobs is None:
            return False
        job = self.brain.jobs.get(str(effect[0].payload.get("effect_id") or ""))
        return bool(job and job.get("status") == "error" and transient_code(job.get("error")))

    # -- one candidate --------------------------------------------------
    def consider(self, candidate: Candidate, *, tracked=frozenset()) -> str:
        brain = self.brain
        from .brain import BrainError
        if brain.jobs is None:
            return self.skip(candidate.step, candidate.target_key, "durable_jobs_required")
        state, claim, _ = claim_state(brain, candidate.target_key)
        if state == "claim_stale":
            state = self.reconcile_stale(candidate, claim)
        if state != "free":
            return self.skip(candidate.step, candidate.target_key, state)
        if candidate.step == STEP_PLAN:
            attempts = self.plan_attempts(brain.graph.require(candidate.observed["idea_id"]))
            if attempts >= PLAN_ATTEMPTS:
                return self.skip(candidate.step, candidate.target_key,
                                 "plan_attempts_exhausted", {"attempts": attempts})
        try:
            proposal = self.validated(candidate)
        except BrainError as exc:
            return self.skip(candidate.step, candidate.target_key, "target_invalid",
                             {"code": _safe_code(exc.code)})
        candidate.proposal = proposal
        evidence, reason = self.prepare(candidate, tracked=tracked)
        if reason:
            return self.skip(candidate.step, candidate.target_key, reason,
                             _trust_detail(evidence.trust))
        with brain._authority_lock:
            claim, reason = self.claim(candidate, evidence)
            if reason:
                return self.skip(candidate.step, candidate.target_key, reason)
            return self.dispatch(candidate, claim, evidence)

    def validated(self, candidate: Candidate) -> dict:
        """The Brain's own target validation and scope checks."""
        base = {key: candidate.proposal[key]
                for key in ("action", "target", "rationale", "ask_first")}
        proposal = self.brain._validate(base)
        proposal.update({key: candidate.proposal[key] for key in
                         ("mission_id", "mission_version", "world_digest", "advance_after_approval", "spec_correction",
                          "spec_shape_rationale")
                         if key in candidate.proposal})
        self.brain._validate_semantics(proposal)
        return proposal

    def prepare(self, candidate, *, tracked):
        """Run the full trust and grant checks once, before any lock."""
        from .brain_delegation import AUTHORIZATION_MODE
        from .brain_maintenance import is_binding
        classification, trust = self.brain._trust_provenance(
            candidate.proposal, extra=candidate.observed.get("trust_context"),
            observed_world_digest=self.world_digest, prefer_grant=True)
        evidence = Evidence(trust=trust, tracked=frozenset(tracked),
                            position=self.observed_position)
        mode = trust.get("authorization_mode")
        if classification.band == brain_trust.BAND_DENIED or mode == "ask_first":
            return evidence, "authorization_required"
        if mode == AUTHORIZATION_MODE:
            binding = trust.get("goal_delegation") or {}
            if candidate.step == STEP_APPROVE and (is_binding(binding)
                    or binding.get("action_class") != brain_trust.CLASS_MISSION_APPROVAL):
                return evidence, "authorization_required"
            if not binding.get("decision_id") or not binding.get("answer_id"):
                return evidence, "grant_unverifiable"
            evidence.grant = {"decision_id": str(binding["decision_id"]),
                              "answer_id": str(binding["answer_id"]),
                              "maintenance": is_binding(binding)}
        elif classification.band != brain_trust.BAND_NON_OPERATIONAL:
            # A trust-ledger graduation has no single revocation fact the
            # lock could compare cheaply, so the pass leaves it to the model.
            return evidence, "ledger_authority_unsupported"
        if candidate.step == STEP_PLAN:
            evidence.scope = self.capacity_scope()
        return evidence, None

    def claim(self, candidate, evidence):
        """Write the claim in a short transaction that compares the evidence."""
        brain = self.brain
        with brain.graph.transaction():
            reason = self.recheck(candidate, evidence)
            if reason:
                return None, reason
            return brain._event(CLAIM_KIND, {
                "repo_root": brain.repo_root, "standing_intent_id": self.goal.id,
                "goal_digest": self.goal.digest, "step": candidate.step,
                "target_key": candidate.target_key, "action": candidate.proposal["action"],
                "observed": dict(candidate.observed),
                "action_class": evidence.trust.get("action_class"),
                "authorization_mode": evidence.trust.get("authorization_mode"),
                **({"grant": dict(evidence.grant)} if evidence.grant else {}),
                "world_digest": self.world_digest,
                "report": f"Progress pass claimed {candidate.step} for "
                          f"{candidate.target_key}.",
            }, self.goal.id), None

    def recheck(self, candidate, evidence, *, effect=None, request=None, claim=None):
        """Cheap exact preconditions, read inside the transaction that writes.

        With ``effect`` unset this guards the claim; otherwise it guards the
        effect's own acceptance transaction for the claim it belongs to.
        """
        brain = self.brain
        if not brain._generation_active():
            return "generation_retired"
        if not _enabled():
            return "brain_disabled"
        reason = self.goal_moved() or self.grant_moved(evidence)
        if reason:
            return reason
        if effect is None:
            if claim_state(brain, candidate.target_key)[0] != "free":
                return "already_claimed"
        else:
            if _events(brain, EFFECT_KIND, limit=1, target_key=candidate.target_key):
                return "effect_accepted"
            if _events(brain, RELEASE_KIND, limit=1, claim_id=claim.id):
                return "claim_released"
            reason = self.request_mismatch(candidate, effect, request)
            if reason:
                return reason
        reason = self.target_moved(candidate)
        if reason:
            return reason
        if candidate.step == STEP_REPLY and evidence.trust.get("action_class") == brain_trust.CLASS_CORRECTIVE_REPLY:
            from .brain import BRAIN_EPOCH
            from .brain_delegation import DelegationError, require_corrective_reply
            try:
                require_corrective_reply(brain.graph, delegation=evidence.trust.get("goal_delegation"),
                    **candidate.proposal["target"], repository_identity=evidence.trust["repository_identity"],
                    brain_epoch=BRAIN_EPOCH, actor=brain.actor)
            except DelegationError:
                return "corrective_binding_changed"
        if candidate.step == STEP_REPAIR:
            from . import brain_delegation as delegation
            from .brain import BRAIN_EPOCH
            try:
                source = _repair_source(brain.graph, brain.graph.require(candidate.observed["mission_id"]), actor=brain.actor)
            except EffectRefused as exc:
                return exc.reason
            if source is None:
                return "repair_lineage_changed"
            try:
                delegation.fresh_monitor_episode_binding(brain.graph, self.goal, source[1],
                    repository_identity=evidence.trust["repository_identity"], brain_epoch=BRAIN_EPOCH)
            except delegation.DelegationError:
                return "repair_evidence_unavailable"
        if effect == _BINDING_EFFECTS[STEP_PLAN] and candidate.step == STEP_PLAN:
            # The current limit, read here like brain.enabled.
            capacity = policy_mod.get_int("admission.max_concurrent_per_repo")
            if self.occupancy(evidence.tracked)[0] >= capacity:
                return "capacity_full"
            if evidence.position is not None:
                # A planning job that finished after the observation may have
                # published a Mission the scope does not hold yet. Refuse for
                # now; the next observation counts it.
                from .storage.effect_guard import jobs_finished_after
                if jobs_finished_after(self.brain.graph, position=evidence.position,
                                       job_kinds=PLANNING_JOB_KINDS):
                    return "planning_finished_after_observation"
        return None

    def goal_moved(self) -> str | None:
        """The goal's head and latest lifecycle fact, as the grant checks read them."""
        from .brain import BRAIN_EPOCH
        from .brain_delegation import _active_goal
        graph, goal = self.brain.graph, self.goal
        if _active_goal(graph, goal, brain_epoch=BRAIN_EPOCH, actor=self.brain.actor):
            return None
        superseded = any(node.type == "Memory" for _, node in graph.neighbors(
            goal.id, edge_type="supersedes", direction="in"))
        return "goal_changed" if superseded else "goal_inactive"

    def grant_moved(self, evidence) -> str | None:
        """The grant still has exactly its one owner Answer and no revocation."""
        grant = evidence.grant
        if grant is None:
            return None
        graph = self.brain.graph
        answers = [node.id for _, node in graph.neighbors(
            grant["decision_id"], edge_type="answers", direction="in") if node.type == "Answer"]
        if answers != [grant["answer_id"]]:
            return "grant_revoked"
        if grant["maintenance"]:
            from .brain_maintenance import REVOKED
            if self.brain.graph.events_with_kind_prefix(
                    kind_prefix=REVOKED, payload_equals={"kind": REVOKED,
                    "decision_id": grant["decision_id"]},
                    creator=brain_trust.OPERATOR_ACTOR, limit=1):
                return "grant_revoked"
        return None

    def request_mismatch(self, candidate, effect, request) -> str | None:
        """The effect must carry exactly the target the pass observed."""
        observed, request = candidate.observed, dict(request or {})
        if effect == "mission.effect_claim":
            ok = (request.get("mission_id") == observed.get("mission_id")
                  and request.get("mission_version") == observed.get("mission_version"))
        elif effect != _BINDING_EFFECTS[candidate.step]:
            return "unexpected_effect"
        elif candidate.step == STEP_PLAN:
            ok = request.get("idea_id") == observed["idea_id"]
        elif candidate.step == STEP_REPLY:
            ok = request.get("conversation_id") == observed["conversation_id"]
        else:
            ok = (request.get("job_id") == observed["job_id"]
                  and request.get("expected_version") == observed["version"])
        return None if ok else "effect_target_mismatch"

    def target_moved(self, candidate: Candidate) -> str | None:
        """Plan and reply targets; a reconcile is exact-version in its own write."""
        brain, observed = self.brain, candidate.observed
        if candidate.step == STEP_PLAN:
            head = brain.graph.head_of(observed["idea_id"])
            if head.id != observed["idea_id"] or head.digest != observed["idea_digest"]:
                return "idea_changed"
            return None
        if candidate.step in {STEP_REPLY, STEP_REPAIR, STEP_APPROVE}:
            version = brain.service.operator_mission_version(observed["mission_id"])
            if version != observed["mission_version"]:
                return "mission_changed"
            if candidate.step == STEP_REPLY and brain.graph.head_of(observed["conversation_id"]).id != observed["conversation_id"]:
                return "conversation_changed"
        return None

    def guard_effect(self, candidate, claim, evidence, refusals, effect, request, effect_id):
        """Runs inside the effect's own write transaction."""
        reason = self.recheck(candidate, evidence, effect=effect, request=request, claim=claim)
        if reason:
            refusals.append(reason)
            raise EffectRefused(reason)
        if effect == _BINDING_EFFECTS[candidate.step]:
            self.bind(candidate, claim, effect, effect_id, "accepted")
            if candidate.step == STEP_REPLY:
                from . import block_remedy
                block_remedy.withdraw(self.brain.service, candidate.observed["mission_id"],
                                      corrective_reply=str(effect_id))
        elif effect == "mission.effect_claim" and effect_id is not None:
            # Same transaction as the Mission claim: only this exact claim
            # may later be released for this progress claim.
            self.brain._event(MISSION_CLAIM_KIND, {
                "repo_root": self.brain.repo_root, "standing_intent_id": self.goal.id,
                "target_key": candidate.target_key, "progress_claim_id": claim.id,
                "mission_claim_id": str(effect_id),
                "report": f"Progress pass recorded its Mission claim for {candidate.target_key}.",
            }, claim.id)

    def dispatch(self, candidate: Candidate, claim, evidence) -> str:
        brain = self.brain
        refusals: list[str] = []

        def guard(effect, request, effect_id):
            self.guard_effect(candidate, claim, evidence, refusals, effect, request, effect_id)

        try:
            with guarded(guard):
                # Authority is rebuilt here, after the claim. The pass never
                # opens an owner card: when the rebuilt decision would ask, or
                # differs from the claim's, the claim is released instead.
                _, fresh = brain._trust_provenance(
                    candidate.proposal, extra=candidate.observed.get("trust_context"),
                    observed_world_digest=self.world_digest, prefer_grant=True)
                if fresh.get("authorization_mode") == "ask_first":
                    refusals.append("authorization_required")
                elif any(fresh.get(key) != evidence.trust.get(key) for key in
                         ("action_class", "authorization_mode", "goal_delegation")):
                    refusals.append("authority_changed")
                if refusals:
                    result = {"status": "stale", "code": "brain.progress_authority_moved"}
                else:
                    # The Brain's own effect path, without its card-opening
                    # dispatch: _execute rechecks the goal and the grant.
                    if (candidate.step == STEP_REPLY and fresh.get("action_class")
                            == brain_trust.CLASS_CORRECTIVE_REPLY):
                        result = self.corrective_reply(candidate, claim, fresh)
                    else:
                        result = brain._execute(candidate.proposal, source=claim.id,
                                                trust_provenance=fresh)
        except Exception as exc:
            if not isinstance(exc, EffectRefused):
                _log_failure("brain.progress_effect_failed", exc)
            result = {"status": "failure", "code": "brain.progress_effect_failed"}
        status = _safe_code(result.get("status")) or "failure"
        code = _safe_code(result.get("code"))
        bound = bool(_events(brain, EFFECT_KIND, limit=1, claim_id=claim.id))
        if not bound and status == "acted":
            # The Brain recorded a completed effect the guard did not see.
            effect = result.get("result")
            identity = (effect.get("job_id") if isinstance(effect, Mapping) else None) \
                or result.get("event_id")
            self.bind(candidate, claim, "brain.action", identity, "recorded")
            bound = True
        if not bound:
            # No effect was accepted: the only accepting write is guarded and
            # binds in the same transaction, and the dispatch returned.
            reason = refusals[-1] if refusals else f"effect_{status}"
            with brain.graph.transaction():
                self.release(candidate, claim, reason,
                             attempt=not refusals and status not in _NOT_ATTEMPTED)
        brain._event(OUTCOME_KIND, {
            "repo_root": brain.repo_root, "standing_intent_id": self.goal.id,
            "step": candidate.step, "target_key": candidate.target_key,
            "action": candidate.proposal["action"], "claim_id": claim.id,
            "status": status, "effect_bound": bound,
            "action_event_id": result.get("event_id"),
            **({"refusal": refusals[-1]} if refusals else {}),
            **({"decision_id": result["decision_id"]} if result.get("decision_id") else {}),
            **({"code": code} if code else {}),
            "report": f"Progress pass {status} for {candidate.target_key}.",
        }, claim.id)
        self.actions.append({"step": candidate.step, "target_key": candidate.target_key,
                             "action": candidate.proposal["action"], "status": status,
                             "claim_id": claim.id, "event_id": result.get("event_id"),
                             "effect_bound": bound,
                             **({"refusal": refusals[-1]} if refusals else {})})
        return status

    def corrective_reply(self, candidate, claim, trust):
        """Accept a durable correction job under the exact Goal binding."""
        from .brain import BRAIN_EPOCH
        from .brain_delegation import require_corrective_reply
        brain, proposal = self.brain, candidate.proposal
        target, binding = proposal["target"], trust["goal_delegation"]
        require_corrective_reply(brain.graph, delegation=binding,
            conversation_id=target["conversation_id"], message=target["message"],
            repository_identity=brain._repository_identity(), brain_epoch=BRAIN_EPOCH, actor=brain.actor)
        admitted = brain.service.claim_operator_brain_action(
            mission_id=proposal["mission_id"], mission_version=proposal["mission_version"],
            world_digest=proposal["world_digest"], action="reply", actor=brain.actor,
            goal_delegation=binding)
        if admitted.get("effect") is not True:
            return {"status": admitted.get("status", "stale"), "result": admitted}
        request = {**target, "actor": brain.actor}
        job_id = brain.jobs.submit(kind="reply", request=request,
            meta={**request, "source_kind": "operator_brain",
                  "engine": brain.graph.require(target["conversation_id"]).payload.get("engine") or "codex"},
            stream_dir=Path(brain.service.state_root) / "oracle-streams")
        result = {"job_id": job_id, "status": "queued"}
        event = brain._event("operator_brain.action", {
            **trust, "repo_root": brain.repo_root,
            "action": "reply", "target": target, "status": "success", "result": result,
            "standing_intent_id": self.goal.id, "mission_id": proposal["mission_id"],
            "mission_version": proposal["mission_version"], "world_digest": proposal["world_digest"],
            "report": "Accepted one corrective reply from the retained candidate and binding review.",
        }, claim.id)
        brain.graph.put_edge(event.id, proposal["mission_id"], "derived_from")
        return {"status": "acted", "result": result, "event_id": event.id}

    def bind(self, candidate, claim, effect, effect_id, how):
        self.brain._event(EFFECT_KIND, {
            "repo_root": self.brain.repo_root, "standing_intent_id": self.goal.id,
            "step": candidate.step, "target_key": candidate.target_key,
            "claim_id": claim.id, "effect": effect,
            "effect_id": str(effect_id) if effect_id is not None else None,
            "binding": how,
            "report": f"Progress pass bound {effect} to {candidate.target_key}.",
        }, claim.id)

    def release(self, candidate, claim, reason, *, attempt):
        """Release a claim with no effect, and the Mission claim it made.

        Callers hold one graph transaction around the release.
        """
        brain = self.brain
        brain._event(RELEASE_KIND, {
            "repo_root": brain.repo_root, "standing_intent_id": self.goal.id,
            "step": candidate.step, "target_key": candidate.target_key,
            "claim_id": claim.id, "reason": reason, "attempt": bool(attempt),
            "report": f"Progress pass released {candidate.target_key}: {reason}.",
        }, claim.id)
        if candidate.step == STEP_REPLY:
            self.release_mission_claims(candidate, claim, reason)

    def release_mission_claims(self, candidate, claim, reason):
        """Unfence only the Mission claim this progress claim created."""
        from .brain_delegation import EFFECT_CLAIM_RELEASED
        brain, observed = self.brain, candidate.observed
        for bound in _events(brain, MISSION_CLAIM_KIND, progress_claim_id=claim.id):
            brain.graph.put_node("Event", {
                "kind": EFFECT_CLAIM_RELEASED, "repo_root": brain.repo_root,
                "mission_id": observed["mission_id"],
                "mission_version": observed["mission_version"],
                "claim_id": bound.payload["mission_claim_id"],
                "progress_claim_id": claim.id, "reason": reason,
            }, {"creator": brain.actor})

    def reconcile_stale(self, candidate: Candidate, claim) -> str:
        """Attach an effect the stale claim produced, or release the claim."""
        brain = self.brain
        stale = Candidate(candidate.step, candidate.target_key, candidate.proposal,
                          dict(claim.payload.get("observed") or {}))
        effect_id = self.existing_effect(stale, _created(claim))
        with brain._authority_lock, brain.graph.transaction():
            state, current, _ = claim_state(brain, candidate.target_key)
            if state != "claim_stale" or current.id != claim.id:
                return state
            # Accepting writes take the same lock, so this read is current.
            effect_id = effect_id or self.existing_effect(stale, _created(claim))
            if effect_id is not None:
                self.bind(stale, claim, "found_after_restart", effect_id, "reconciled")
                return "effect_accepted"
            self.release(stale, claim, "stale_without_effect", attempt=True)
        return claim_state(brain, candidate.target_key)[0]

    def existing_effect(self, candidate: Candidate, since: datetime) -> str | None:
        """A live job accepted for this target since the claim.

        A finished job either moved the target, which the target checks then
        refuse, or produced no effect; neither makes a retry a duplicate.
        """
        observed, brain = candidate.observed, self.brain
        if candidate.step in {STEP_REPAIR, STEP_APPROVE}:
            claims = _events(brain, "operator_brain.effect_claimed", limit=1,
                mission_id=observed["mission_id"], mission_version=observed["mission_version"])
            return claims[0].id if claims else None
        if candidate.step == STEP_RECONCILE:
            job = brain.jobs.get(observed["job_id"])
            moved = not isinstance(job, Mapping) or job.get("version") != observed["version"]
            return f"{observed['job_id']}:{observed['version']}" if moved else None
        kind, association, target = (("plan_queued_idea", "idea", observed.get("idea_id"))
                                     if candidate.step == STEP_PLAN
                                     else ("reply", "conversation",
                                           observed.get("conversation_id")))
        if _native(brain.graph):
            from .storage.effect_guard import accepted_job
            return accepted_job(brain.graph, kind=kind, association_type=association,
                                association_id=target, since=since,
                                job_statuses=LIVE_JOB_STATUSES)
        return next((str(job["job_id"]) for job in brain.jobs.snapshot()
                     if job.get("kind") == kind and job.get("status") in LIVE_JOB_STATUSES
                     and (job.get("association") or {}).get("id") == target), None)

    def skip(self, step: str, target_key: str, reason: str, detail=None) -> str:
        """Record why a candidate was skipped, once per reason change."""
        brain = self.brain
        self.skipped.append({"step": step, "target_key": target_key, "reason": reason})
        latest = _events(brain, SKIP_KIND, limit=1, standing_intent_id=self.goal.id,
                         target_key=target_key)
        if latest and latest[0].payload.get("reason") == reason:
            return "skipped"
        brain._event(SKIP_KIND, {
            "repo_root": brain.repo_root, "standing_intent_id": self.goal.id,
            "step": step, "target_key": target_key, "reason": reason,
            **({"detail": detail} if detail else {}),
            **_skip_report(step, target_key, reason),
        }, self.goal.id)
        return "skipped"


def _skip_report(step: str, target_key: str, reason: str) -> dict:
    """A plain skip report, or a pending decision framed for the model turn."""
    if reason not in MODEL_DECISION_SKIPS:
        return {"report": f"Progress pass skipped {step} for {target_key}: {reason}."}
    return {"pending_model_decision": True,
            "report": (f"Progress pass left {step} for {target_key} to the model turn "
                       f"as a pending decision ({reason}).")}


def idea_decisions(brain, goal, targets, holds=()) -> list[dict]:
    """Queued goal Ideas whose latest plan skip left a decision to the model.

    An Idea under an unreleased hold is already answered.
    """
    rows = []
    for idea_id in _undecided_queued_ideas(targets, holds):
        latest = _events(brain, SKIP_KIND, limit=1, standing_intent_id=goal.id,
                         target_key=f"plan:{idea_id}")
        if latest and latest[0].payload.get("reason") in MODEL_DECISION_SKIPS:
            rows.append({"idea_id": idea_id, "reason": latest[0].payload["reason"],
                         "skip_event_id": latest[0].id})
    return rows


def _undecided_queued_ideas(targets, holds) -> list[str]:
    held = {str(row.get("idea_id")) for row in holds or [] if not row.get("released")}
    return [str(target.get("id")) for target in targets or []
            if target.get("type") == "Idea" and target.get("status") == "queued"
            and str(target.get("id")) not in held]


def unanswered_idea_decisions(state: Mapping, proposals) -> list[str]:
    """Listed ``idea_decisions`` ids no proposal plans, holds or names in a report."""
    listed = [str(row.get("idea_id")) for row in state.get("idea_decisions") or []
              if isinstance(row, Mapping)]
    return [idea_id for idea_id in listed
            if not any(_answers_idea(proposal, idea_id) for proposal in proposals)]


def _answers_idea(proposal: Mapping, idea_id: str) -> bool:
    target = proposal.get("target") or {}
    if proposal.get("action") in {"plan_queued", "hold"}:
        return target.get("idea_id") == idea_id
    return (proposal.get("action") == "report_only"
            and idea_id in f"{target.get('message') or ''} {proposal.get('rationale') or ''}")


def _unknown_outcome(job: Mapping) -> bool:
    return bool(job.get("reconciliation_required")
                or (job.get("error") or {}).get("code") == UNKNOWN_OUTCOME)


def _trust_detail(trust: Mapping) -> dict:
    eligibility = trust.get("eligibility") or {}
    return {"action_class": trust.get("action_class"),
            "trust_band": trust.get("trust_band"),
            "eligibility_reason": eligibility.get("reason")}


def _planning_engine(brain) -> str:
    """The planner the web Build handoff uses when a request names none."""
    from .server import default_planning_engine
    return default_planning_engine(brain.service)


def _criteria(brain, mission_id: str) -> list[str]:
    from .mission_contract import mission_contract
    mission = brain.graph.get(mission_id)
    return list(mission_contract(mission.payload).success_criteria) if mission is not None else []


def corrective_message(brain, mission_id: str, diagnosis: Mapping) -> str:
    """Quote the complete binding review, anchored to the retained candidate."""
    from .brain_delegation import corrective_evidence
    evidence = diagnosis.get("evidence") or {}
    facts = corrective_evidence(brain.graph, mission_id, run_id=evidence.get("run_id"))
    review = facts["review"].payload if facts else evidence
    criteria = _criteria(brain, mission_id)
    codes = list(review.get("blockers") or diagnosis.get("blockers") or [])
    positions = set(review.get("unverified_criteria") or [])
    blocked = []
    for item in codes:
        code = str(item)
        match = _CRITERION_CODE.match(code.strip())
        position = int(match.group(1)) if match else 0
        if 0 < position <= len(criteria):
            positions.add(position)
            blocked.append(f"- {code}: {criteria[position - 1]}")
        else:
            blocked.append(f"- {code}")
    # Missing criterion confirmations are never credited by inference.
    for position in sorted(positions or range(1, len(criteria) + 1)):
        if 0 < position <= len(criteria):
            blocked.append(f"- Criterion {position}: {criteria[position - 1]}")
    candidate = facts["candidate"] if facts else None
    head = candidate.payload["head_commit"] if candidate else evidence.get("head_commit")
    parts = [f"Corrective reply for Build {mission_id}: start from the retained candidate commit {head}.",
        "Record that commit as the executor's starting point; check out its content before making changes.",
        "Unconfirmed criteria and review blockers (quoted):\n" + "\n".join(blocked)]
    for field in ("findings", "drift_reasons", "analysis", "notes"):
        value = review.get(field)
        if value:
            quoted = "\n".join(f"- {item}" for item in value) if isinstance(value, (list, tuple)) else str(value)
            parts.append(f"Review {field} (quoted):\n{quoted}")
    parts.append(
        "Make the smallest fix addressing each finding, and add a test exercising each finding. "
        "Restate every finding as a success criterion. Keep all other success criteria, proof obligations, "
        "the accepted goal, included scope, writable paths, exclusions and limits unchanged. "
        "Preserve the work the review already accepted. Return a complete corrected successor proposal "
        "through the normal approval flow.")
    return "\n\n".join(parts)


# -- judgment and status --------------------------------------------------
#: Pass results under which the pass ran for the active goal.
PASS_RAN = frozenset({"acted", "idle"})
#: Mission states the pipeline advances by itself. A move among them, or a
#: change inside one, needs no new judgment.
ROUTINE_MISSION_STATES = frozenset({"APPROVED", "RUNNING", "VERIFYING", "REVIEWING"})
#: Idea target states the pass itself moves a target between.
ROUTINE_TARGET_STATES = frozenset({"queued", "planning"})
#: Pass skip and refusal reasons that are ordinary waits, not blocks.
ROUTINE_SKIPS = frozenset({
    "capacity_full", "release_drain", "reconciling_this_tick", "claim_pending", "effect_accepted",
    "refusal_backoff", "already_claimed", "planning_finished_after_observation", "waiting_product_observation"})
#: Skip reasons the pass leaves to the next model turn as a pending decision.
MODEL_DECISION_SKIPS = frozenset({"ledger_authority_unsupported"})
#: Board facts whose change alone never needs judgment.
_COUNT_FACTS = frozenset({"queued_idea_depth", "agentos_runtime"})
_BLOCKED_MISSION_STATES = ("FAILED", "RECOVERY_REQUIRED", "RECOMPOSE_BLOCKED")
_OWNER_BLOCKS = frozenset({"authorization_required", "grant_unverifiable",
                           "grant_revoked", "owner_decision_open"})
_REASON_LIMIT = 8


def progress_facts(brain, state: Mapping) -> dict:
    """The board facts behind the progress digest, kept for one comparison.

    ``control`` is the progress key with no board facts. It changes only when
    the goal, the active branch or a pending owner conversation changes.
    """
    from .brain import _PROGRESS_KEYS, _stable_progress_value
    facts = {key: _stable_progress_value(state.get(key))
             for key in (*_PROGRESS_KEYS, "maintenance_grants")}
    facts["control"] = brain.progress_digest({})
    return facts


def judgment_reasons(brain, before: Mapping, after: Mapping, summary: Mapping) -> list[str]:
    """Why a state change needs a model turn; empty when code can settle it."""
    reasons = []
    before, after = _routine_repair_facts(brain, before, after)
    if before.get("control") != after.get("control"):
        reasons.append("goal_or_owner_turn_changed")
    for key in sorted(set(before) | set(after)):
        old, new = before.get(key), after.get(key)
        if key == "control" or key in _COUNT_FACTS or old == new:
            continue
        rule = _FACT_RULES.get(key)
        reason = rule(old, new) if rule is not None else "changed"
        if reason:
            reasons.append(f"{key}:{reason}")
    reasons += [f"pass:{reason}" for reason, _row in _stopped(summary)]
    if brain.pending_continuation() is not None:
        reasons.append("continuation_pending")
    return list(dict.fromkeys(reasons))[:_REASON_LIMIT]


def _routine_repair_facts(brain, before, after):
    """The accepted repair's pipeline and successful planning need no new decision."""
    if (not before.get("repair_progress") and not after.get("repair_progress")
            or not hasattr(brain, "graph") or not _native(brain.graph)):
        return before, after
    from . import brain_delegation as delegation
    missions, associations = set(), set()
    routine = IN_FLIGHT_STATES | {"MERGED"}
    for row in [*(before.get("missions") or []), *(after.get("missions") or [])]:
        node = brain.graph.get(row.get("mission_id"))
        if node is None:
            continue
        try:
            if _repair_source(brain.graph, node, actor=brain.actor) is None:
                continue
        except EffectRefused:
            continue
        missions.add(node.id)
        associations.add(node.id)
        idea = delegation.resolve_origin_idea(brain.graph, node)
        if idea is not None:
            associations.update(delegation._idea_family_ids(brain.graph, idea))
        if row.get("conversation_id"):
            associations.add(row["conversation_id"])
    def filtered(facts):
        result = dict(facts)
        result["missions"] = [row for row in facts.get("missions") or []
            if row.get("mission_id") not in missions or row.get("state") not in routine]
        result["assignment_targets"] = [row for row in facts.get("assignment_targets") or []
            if row.get("id") not in associations]
        result["planning_jobs"] = [row for row in facts.get("planning_jobs") or []
            if (row.get("association") or {}).get("id") not in associations
            or row.get("status") not in {"queued", "running", "done"}]
        result["open_decisions"] = [row for row in facts.get("open_decisions") or []
            if row.get("mission_id") not in missions or row.get("kind") != "mission_approval"]
        return result
    return filtered(before), filtered(after)


def settle_routine(brain, *, before: str | None, after: str) -> None:
    """Record a routine change as a settled continuation; no model turn ran."""
    brain._record_continuation(before=before, after=after, pending=False,
                               reason="routine_state_change", result={"status": "idle"})


def _stopped(summary: Mapping) -> list[tuple]:
    """``(reason, row)`` for each candidate the pass could not settle by itself."""
    rows = [(row.get("reason"), row) for row in summary.get("skipped") or []]
    rows += [(row.get("refusal") or f"effect_{row.get('status')}", row)
             for row in summary.get("actions") or [] if row.get("status") != "acted"]
    return [(_safe_code(reason) or "unknown", row) for reason, row in rows
            if reason not in ROUTINE_SKIPS]


def _rows(value, key: str) -> dict:
    return {str(row.get(key)): row for row in value or [] if isinstance(row, Mapping)}


def _mission_change(old, new) -> str | None:
    before, after = _rows(old, "mission_id"), _rows(new, "mission_id")
    for mission_id, row in after.items():
        prior = before.get(mission_id)
        if prior is None:
            return "mission_added"
        if row != prior and not (prior.get("state") in ROUTINE_MISSION_STATES
                                 and row.get("state") in ROUTINE_MISSION_STATES):
            return "mission_" + str(row.get("state") or "unknown").lower()
    return "mission_left_board" if set(before) - set(after) else None


def _code_settles(job: Mapping) -> bool:
    """A failed planning job the pass reconciles or the transient retry requeues."""
    from .planning_retry_transient import MAX_AUTOMATIC_ATTEMPTS, transient_code
    error = job.get("error")
    if isinstance(error, Mapping) and error.get("code") == UNKNOWN_OUTCOME:
        return True
    attempt = job.get("attempt")
    return (transient_code(error) is not None and type(attempt) is int
            and attempt < MAX_AUTOMATIC_ATTEMPTS)


def _job_change(old, new, *, planning=False) -> str | None:
    """Queued and running jobs are waits; a row leaving the bounded list is not news."""
    before = _rows(old, "job_id")
    for job_id, row in _rows(new, "job_id").items():
        if (row == before.get(job_id) or row.get("status") in LIVE_JOB_STATUSES
                or (planning and _code_settles(row))):
            continue
        return "job_" + str(row.get("status") or "unknown")
    return None


def _target_change(old, new) -> str | None:
    """Targets keep their order; planning revises an Idea, so its head id moves."""
    old, new = list(old or []), list(new or [])
    if len(old) != len(new):
        return "targets_changed"
    for prior, row in zip(old, new):
        if row == prior:
            continue
        same = all(row.get(key) == prior.get(key) for key in ("type", "label"))
        if not same or row.get("status") not in ROUTINE_TARGET_STATES:
            return "target_" + str(row.get("status") or "changed")
    return None


def _status_is(expected: str):
    def rule(_old, new):
        status = new.get("status") if isinstance(new, Mapping) else None
        return None if status == expected else f"status_{status}"
    return rule


def _repair_change(old, new):
    if new and new.get("status") not in {"healthy", "unavailable"} and new.get("stage") in {"observed", "diagnosing"} and new != old:
        return "product_diagnosis_required"
    if new and new.get("blocker") and (not old or new.get("blocker") != old.get("blocker")):
        return "repair_blocked"
    return None


_FACT_RULES = {
    "answered_authorization_ids": lambda old, new: (
        "owner_authorized" if set(new or []) - set(old or []) else None),
    "repair_progress": _repair_change,
    "missions": _mission_change,
    "planning_jobs": lambda old, new: _job_change(old, new, planning=True),
    "landing_jobs": _job_change,
    "browser_jobs": _job_change,
    "assignment_targets": _target_change,
    "deploy": _status_is("attested"),
    "canonical_gate": _status_is("passed"),
}


def status_brief(state: Mapping, summary: Mapping, *, digest: str | None, at: str) -> dict:
    """Ordinary goal status from retained facts; no model is involved."""
    missions = [row for row in state.get("missions") or [] if isinstance(row, Mapping)]
    stages: dict[str, int] = {}
    for row in missions:
        stages[str(row.get("state"))] = stages.get(str(row.get("state")), 0) + 1
    queued = [str(row.get("id")) for row in state.get("assignment_targets") or []
              if isinstance(row, Mapping) and row.get("type") == "Idea"
              and row.get("status") == "queued"]
    live_jobs = sum(1 for row in state.get("planning_jobs") or []
                    if isinstance(row, Mapping) and row.get("status") in LIVE_JOB_STATUSES)
    acted = [row.get("target_key") for row in summary.get("actions") or []
             if row.get("status") == "acted"]
    blocker = _blocker(state, summary, missions)
    waiting = any(row.get("reason") == "capacity_full" for row in summary.get("skipped") or [])
    in_flight = [str(row.get("mission_id")) for row in missions
                 if row.get("state") in IN_FLIGHT_STATES]
    drain = summary.get("release_drain") or {}
    if drain.get("active"):
        step = {"code": "wait_for_release", "target": drain["commit"],
                "held_minutes": drain["held_seconds"] // 60}
    elif blocker is not None:
        step = _blocker_step(blocker)
    elif queued:
        step = {"code": "wait_for_capacity" if waiting else "plan_queued", "target": queued[0]}
    elif in_flight or live_jobs:
        step = {"code": "wait_for_work", "target": in_flight[0] if in_flight else None}
    elif any(row.get('state') == 'DRAFT_READY' for row in missions):
        step = {'code': 'wait_for_merge', 'target': next(row['mission_id'] for row in missions if row.get('state') == 'DRAFT_READY')}
    elif any(row.get('state') == 'MERGED' for row in state.get('recent_history') or []):
        step = {'code': 'verify_deployment', 'target': next(row['mission_id'] for row in state['recent_history'] if row.get('state') == 'MERGED')}
    else:
        step = {"code": "wait_for_change", "target": None}
    stage = {"missions": dict(sorted(stages.items())), "queued_ideas": len(queued),
             "live_planning_jobs": live_jobs}
    return {"result": {"pass": summary.get("status"), "acted": acted},
            **({"repair": state["repair_progress"]} if state.get("repair_progress") else {}),
            "stage": stage, "blocker": blocker, "next_action": step,
            "at": at, "progress_digest": digest,
            "report": _brief_text(acted, stage, blocker, step)}


def _blocker(state, summary, missions) -> dict | None:
    stopped = _stopped(summary)
    if stopped:
        reason, row = stopped[0]
        return {"code": reason, "target": row.get("target_key")}
    for row in missions:
        if row.get("state") in _BLOCKED_MISSION_STATES:
            return {"code": "mission_" + str(row["state"]).lower(),
                    "target": row.get("mission_id")}
    for row in state.get("open_decisions") or []:
        if isinstance(row, Mapping) and row.get("kind") != brain_trust.RATIFICATION_KIND:
            return {"code": "owner_decision_open", "target": row.get("decision_id")}
    if state.get("holds"):
        return {"code": "hold", "target": None}
    gate = state.get("canonical_gate")
    if isinstance(gate, Mapping) and gate.get("status") == "failed":
        return {"code": "gate_failed", "target": gate.get("commit")}
    return None


def _blocker_step(blocker) -> dict:
    if blocker["code"] in MODEL_DECISION_SKIPS:
        return {"code": "model_decision",
                "target": str(blocker["target"] or "").removeprefix("plan:") or None}
    return {"code": ("owner_answer" if blocker["code"] in _OWNER_BLOCKS else "model_turn"),
            "target": blocker["target"]}


def _block_text(blocker, step) -> str:
    if step["code"] == "model_decision":
        return (f"A model decision is needed on {step['target']}: the progress pass "
                f"left its plan step to the model turn ({blocker['code']}).")
    return (f"Blocked: {blocker['code']} on {blocker['target']}." if blocker
            else "Nothing is blocked.")


def _brief_text(acted, stage, blocker, step) -> str:
    done = (f"The progress pass acted on {', '.join(map(str, acted))}." if acted
            else "No mechanical step was needed.")
    counts = ", ".join(f"{count} {name.lower()}" for name, count in stage["missions"].items())
    where = (f"Builds: {counts}." if counts else "No Builds in flight.") + (
        f" Ideas queued: {stage['queued_ideas']}." if stage["queued_ideas"] else "")
    block = _block_text(blocker, step)
    target = f" ({step['target']})" if step["target"] else ""
    if step["code"] == "wait_for_release":
        return (f"{done} {where} Holding new work for release {step['target']} "
                f"(held {step['held_minutes']} minutes). Next: wait_for_release.")
    return f"{done} {where} {block} Next: {step['code']}{target}."


__all__ = ["CLAIM_KIND", "EFFECT_KIND", "OUTCOME_KIND", "RELEASE_KIND", "SKIP_KIND",
           "claim_state", "corrective_message", "idea_decisions", "judgment_reasons",
           "progress_facts", "run_pass", "settle_routine", "status_brief",
           "unanswered_idea_decisions"]
