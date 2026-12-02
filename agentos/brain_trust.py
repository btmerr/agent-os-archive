"""Durable, graph-derived authorization policy for Operator Brain actions.

The ledger deliberately has no mutable projection.  Every snapshot is rebuilt
from the Decision, Answer, and Event facts written by :mod:`agentos.brain`.
Action names and affected paths are classified here, at the harness boundary;
model-provided trust labels are never inputs to the decision.
"""

from __future__ import annotations
from .storage.node_reads import iter_select, publication_positions, links_precede_node

import fnmatch
from itertools import islice
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import re
from pathlib import PurePosixPath
from types import SimpleNamespace
from typing import Any, Iterable, Mapping

from . import policy as policy_mod
from .policy import FLOOR_MODULES
from .ids import content_digest
from .transitions import FINAL_STATES
from .storage.node_reads import select as native_nodes


CONTRACT_VERSION = 1

BAND_NEVER_GRADUATING = "never_graduating"
BAND_GRADUATING = "graduating"
BAND_DENIED = "denied"
BAND_UNKNOWN = "unknown"
BAND_NON_OPERATIONAL = "non_operational"

CLASS_MISSION_APPROVAL = "mission_approval"
CLASS_CANCEL_SUPERSEDE = "cancel_supersede"
CLASS_DEPLOY_ADJACENT = "deploy_adjacent"
CLASS_PLAN_QUEUED = "plan_queued"
CLASS_DERIVED_IDEA = "derived_idea"
CLASS_SUBMIT_IDEA = "submit_idea"
DERIVED_IDEA_EVIDENCE_KINDS = frozenset({
    "operator_brain.goal_acceptance", "operator_brain.recovery_diagnosis",
    "operator_brain.monitor_episode",
})
CLASS_CORRECTIVE_REPLY = "corrective_reply"
CLASS_PLANNING_ANSWER = "planning_answer"
CLASS_PLANNING_RETRY = "planning_retry"
CLASS_RETRY = "retry"
CLASS_TOLL_RERECORD = "toll_rerecord"
CLASS_TEST_EXPECTATION_FIX_FORWARD = "test_expectation_fix_forward"
CLASS_GATE_REPAIR = "gate_repair"
CLASS_ENFORCEMENT_CORE_EDIT = "enforcement_core_edit"
CLASS_UNKNOWN = "unknown_operational"
CLASS_REPORT_ONLY = "report_only"
CLASS_HOLD = "hold"

_NEVER_GRADUATING_ACTIONS = {
    "approve": CLASS_MISSION_APPROVAL, "gate_spec": CLASS_MISSION_APPROVAL,
    "cancel": CLASS_CANCEL_SUPERSEDE, "supersede": CLASS_CANCEL_SUPERSEDE,
    "land": CLASS_DEPLOY_ADJACENT, "retry_delivery": CLASS_DEPLOY_ADJACENT,
    "deploy": CLASS_DEPLOY_ADJACENT, "restart": CLASS_DEPLOY_ADJACENT,
    "deploy_adjacent": CLASS_DEPLOY_ADJACENT,
}

AUTHORIZATION_KIND = "operator_brain.authorization"
RATIFICATION_KIND = "operator_brain.trust_ratification"
GOAL_RATIFICATION_KIND = "operator_brain.goal_ratification"
RATIFICATION_GRANT_KIND = "operator_brain.ratification_grant"
RATIFICATION_GRANT_INVALIDATED_KIND = "operator_brain.ratification_grant_invalidated"
SUCCESSFUL_GOAL_OUTCOMES = frozenset({"MERGED", "ALREADY_SATISFIED"})
ACTION_EVENT_KIND = "operator_brain.action"
OPERATOR_ACTOR = "operator-brain"
AUTO_RATIFY_ACTOR = "policy:brain.trust.auto_ratify"
MISSION_GRADE_KIND = "operator_brain.mission_grade"
GOAL_RATIFICATION_GRADER = "policy:brain.trust.goal_ratification"
GOAL_RATIFICATION_GRADE_REASONING = "Owner ratified this MERGED mission."

# A grant is a bounded, exact-scope promise: one hour, ten uses, never
# renewed and never widened (see brain_delegation._action_ratification and
# record_decision_answer below). The offer is fixed; there is no settings
# surface that can change it.
GRANT_LIFETIME_SECONDS = 3600
GRANT_USE_LIMIT = 10
RATIFICATION_GRANT_ACTOR = "policy:brain.trust.ratification_grant"
RATIFICATION_GRANT_CONSUMPTION_KIND = (
    "operator_brain.trust_ratification_grant_consumption")
# One version per action class' mechanical candidate-binding rule (which
# proposal fields the eligibility handler ties the action to). Bumping an
# entry here is the harness's own signal that a class' binding rule changed;
# it is never read from a proposal or model claim.
CANDIDATE_BINDING_VERSIONS: dict[str, int] = {
    CLASS_DERIVED_IDEA: 1,
    CLASS_PLAN_QUEUED: 1,
    CLASS_PLANNING_ANSWER: 1,
    CLASS_CORRECTIVE_REPLY: 1,
    CLASS_RETRY: 1,
    CLASS_TOLL_RERECORD: 1,
    CLASS_TEST_EXPECTATION_FIX_FORWARD: 1,
    CLASS_GATE_REPAIR: 1,
}

_DELEGATED_GRADER = re.compile(
    r"^(?P<grader>[A-Za-z0-9][A-Za-z0-9._:-]*), delegated by "
    r"(?P<delegator>[A-Za-z0-9][A-Za-z0-9._:@+-]*) \(grading\)$")


class MissionGradeError(RuntimeError):
    """Stable refusal raised by the mission-grade recording boundary."""

    def __init__(self, code: str, detail: object = None) -> None:
        self.code = code
        self.detail = detail
        super().__init__(code + (f": {detail}" if detail is not None else ""))


class _GrantUseExpired(MissionGradeError):
    """Abort an atomic batch if its recorded answer crossed the deadline."""


@dataclass(frozen=True)
class Classification:
    action_class: str
    band: str
    affected_enforcement_paths: tuple[str, ...] = ()


def _normalized_paths(values: Iterable[object]) -> tuple[str, ...]:
    if isinstance(values, (str, bytes)):
        values = (values,)
    normalized = []
    for value in values:
        path = str(value or "").strip().replace("\\", "/").lstrip("./")
        if path:
            normalized.append(path.rstrip("/"))
    return tuple(dict.fromkeys(normalized))


def _path_covers(candidate: str, protected: str) -> bool:
    """Whether one changed/writable path can address a floor module."""
    if candidate == protected or candidate.startswith(protected + "/"):
        return True
    if protected.startswith(candidate.rstrip("/") + "/"):
        return True
    return any(char in candidate for char in "*?[") and fnmatch.fnmatch(
        protected, candidate)


def named_enforcement_paths(payload: Mapping[str, object]) -> tuple[str, ...]:
    """Enforcement-floor files an Idea names in its text or declares as
    writable. Brain cannot approve a Mission that reaches these files, so
    an Idea whose own text already proves that outcome is never planned
    without a card."""
    text = str(payload.get("text") or "").replace("\\", "/")
    named = tuple(path for path in FLOOR_MODULES if path in text)
    declared = payload.get("writable_paths") or ()
    return tuple(dict.fromkeys(
        (*named, *enforcement_path_matches(declared))))


def enforcement_path_matches(paths: Iterable[object]) -> tuple[str, ...]:
    """Return the canonical floor entries reached by ``paths``.

    The inventory is imported from policy.py; this module never carries a
    second list that can drift from the enforcement floor.
    """
    candidates = _normalized_paths(paths)
    return tuple(
        protected for protected in FLOOR_MODULES
        if any(_path_covers(candidate, protected) for candidate in candidates)
    )


def classify_action(
    proposal: Mapping[str, Any], *, affected_paths: Iterable[object] = (),
) -> Classification:
    """Harness-classify an action, ignoring any supplied class/band labels."""
    action = str(proposal.get("action") or "")
    if action == "report_only":
        return Classification(CLASS_REPORT_ONLY, BAND_NON_OPERATIONAL)
    protected = enforcement_path_matches(affected_paths)
    if protected:
        return Classification(
            CLASS_ENFORCEMENT_CORE_EDIT, BAND_DENIED, protected)

    if action == 'retry_planning':
        return Classification(CLASS_PLANNING_RETRY, BAND_NEVER_GRADUATING)
    if action in _NEVER_GRADUATING_ACTIONS:
        return Classification(_NEVER_GRADUATING_ACTIONS[action], BAND_NEVER_GRADUATING)
    if action == "plan_queued":
        return Classification(CLASS_PLAN_QUEUED, BAND_GRADUATING)
    target = proposal.get("target")
    if (action == "submit_idea" and isinstance(target, Mapping)
            and isinstance(target.get("evidence_id"), str)
            and target["evidence_id"].strip()):
        return Classification(CLASS_DERIVED_IDEA, BAND_GRADUATING)
    if action == "submit_idea":
        return Classification(CLASS_SUBMIT_IDEA, BAND_NEVER_GRADUATING)
    if action == 'reply' and isinstance(target, Mapping) and 'amendments' in target:
        # A changed owner control or scope is not a graduated prose correction.
        return Classification('planning_amendment', BAND_NEVER_GRADUATING)
    if action == "reply" and proposal.get("spec_correction") is True:
        return Classification(CLASS_CORRECTIVE_REPLY, BAND_GRADUATING)
    if action == "reply" and proposal.get("planning_answer") is True:
        return Classification(CLASS_PLANNING_ANSWER, BAND_GRADUATING)
    if action == "reply":
        # An unlabeled reply to a planner is still a correction of its plan;
        # the goal grant decides whether it runs without the owner (2026-11-03:
        # an unlabeled trial correction waited 40 minutes as unknown_operational).
        return Classification(CLASS_CORRECTIVE_REPLY, BAND_GRADUATING)
    if action in {"retry_run", "retry_pipeline"}:
        return Classification(CLASS_RETRY, BAND_GRADUATING)
    if action in {"toll_land", "toll_rerecord", "rerecord_toll"}:
        return Classification(CLASS_TOLL_RERECORD, BAND_GRADUATING)
    if action in {"fix_forward_ship", "test_expectation_fix_forward"}:
        return Classification(
            CLASS_TEST_EXPECTATION_FIX_FORWARD, BAND_GRADUATING)
    if action == "queue_gate_repair":
        return Classification(CLASS_GATE_REPAIR, BAND_GRADUATING)
    if action == "reconcile_planning":
        return Classification("planning_reconciliation", BAND_NON_OPERATIONAL)
    if action == "hold":
        # A hold changes only what the Brain will do next (it defers its
        # own planning); nothing runs, so it needs no grant.
        return Classification(CLASS_HOLD, BAND_NON_OPERATIONAL)
    return Classification(CLASS_UNKNOWN, BAND_UNKNOWN)


def _idea_section(text: object, heading: str) -> list[str]:
    """Read one required Idea section; duplicate or empty sections refuse."""
    if not isinstance(text, str):
        return []
    entries, count, active = [], 0, False
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("#"):
            active = line == heading
            count += int(active)
        elif active and line:
            entries.append(line)
    return entries if count == 1 else []


def _derivation_path_valid(path: str) -> bool:
    return bool(path and not path.startswith("/")
                and PurePosixPath(path).parts and path not in {".", "./"}
                and ".." not in PurePosixPath(path).parts
                and not any(char in path for char in "*?[]{}\\\0`")
                and not any(char.isspace() for char in path))


def derived_idea_text_reason(text: object, evidence_id: str, paths) -> str | None:
    """Validate the exact citation and every declared repository path."""
    citations = _idea_section(text, "## Evidence")
    if not citations or citations[0] != evidence_id:
        return "evidence_not_cited"
    entries = _idea_section(text, "## Writable paths")
    declared = [path.strip() for line in entries for path in line.split(",")]
    if enforcement_path_matches(declared):
        return "enforcement_path"
    if (not declared or not isinstance(paths, (list, tuple)) or not paths
            or not all(isinstance(path, str) and _derivation_path_valid(path)
                       for path in (*declared, *paths))):
        return "derivation_path_out_of_scope"
    if any(not any(path == prefix.rstrip("/")
                   or path.startswith(prefix.rstrip("/") + "/")
                   for prefix in paths) for path in declared):
        return "derivation_path_out_of_scope"
    return None


def _derived_idea_eligibility(proposal: Mapping, context: Mapping) -> dict:
    target = proposal.get("target")
    target = target if isinstance(target, Mapping) else {}
    evidence_id = target.get("evidence_id")
    budget = context.get("derived_budget_remaining")
    checks = (
        (isinstance(evidence_id, str) and bool(evidence_id.strip())
         and evidence_id == context.get("evidence_id"), "evidence_id_mismatch"),
        (isinstance(context.get("evidence_kind"), str)
         and context["evidence_kind"] in DERIVED_IDEA_EVIDENCE_KINDS,
         "evidence_kind_not_derivable"),
        (bool(context.get("goal_id"))
         and context.get("evidence_goal_id") == context.get("goal_id"),
         "evidence_out_of_scope"),
        (type(budget) is int and budget > 0, "derived_budget_exhausted"),
    )
    reason = next((reason for valid, reason in checks if not valid), None)
    reason = reason or derived_idea_text_reason(
        target.get("text"), evidence_id, context.get("derivation_paths"))
    return {"eligible": reason is None,
            "reason": reason or "evidence_bound_derived_idea"}


def _plan_queued_eligibility(proposal: Mapping, context: Mapping) -> dict:
    target = proposal.get("target") or {}
    proven = all((
        context.get("idea_status") == "queued",
        context.get("idea_in_repository") is True,
        str(target.get("idea_id") or "") == str(context.get("idea_id") or ""),
    ))
    return {
        "eligible": proven,
        "reason": "scoped_queued_idea" if proven else "queued_idea_scope_unproven",
        "idea_id": context.get("idea_id"),
        "idea_status": context.get("idea_status"),
        "idea_in_repository": context.get("idea_in_repository") is True,
    }


def _corrective_reply_eligibility(proposal: Mapping, context: Mapping) -> dict:
    target = proposal.get("target") or {}
    correction = context.get("corrective_reply")
    proven = all((
        context.get("mission_state") == "SPEC_READY",
        bool(context.get("conversation_id")),
        str(target.get("conversation_id") or "")
        == str(context.get("conversation_id")),
        isinstance(correction, str) and bool(correction),
        target.get("message") == correction,
        proposal.get("spec_correction") is True,
    ))
    return {
        "eligible": proven,
        "reason": ("spec_ready_corrective_reply" if proven
                   else "corrective_reply_not_proven_spec_ready"),
        "mission_id": context.get("mission_id"),
        "mission_state": context.get("mission_state"),
        "conversation_id": context.get("conversation_id"),
    }


def _retry_eligibility(proposal: Mapping, context: Mapping) -> dict:
    action = str(proposal.get("action") or "")
    diagnosis = context.get("recovery_diagnosis")
    proposed = diagnosis.get("proposed_action") if isinstance(
        diagnosis, Mapping) else None
    budget_limit = diagnosis.get("budget_limit") if isinstance(
        diagnosis, Mapping) else None
    attempts = context.get("recovery_attempts")
    proven = all((
        isinstance(diagnosis, Mapping),
        isinstance(diagnosis, Mapping)
        and diagnosis.get("kind") == "operator_brain.recovery_diagnosis",
        isinstance(diagnosis, Mapping)
        and diagnosis.get("mission_id") == context.get("mission_id"),
        isinstance(diagnosis, Mapping)
        and diagnosis.get("disposition") == action,
        isinstance(proposed, Mapping) and proposed.get("action") == action,
        proposal.get("target", {}).get("mission_id") == context.get("mission_id"),
        type(budget_limit) is int and budget_limit > 0,
        type(attempts) is int and type(budget_limit) is int
        and attempts < budget_limit,
        context.get("mission_state") in {"FAILED", "RECOVERY_REQUIRED"},
    ))
    return {
        "eligible": proven,
        "reason": ("legal_budgeted_retry" if proven
                   else "retry_legality_or_budget_unproven"),
        "mission_id": context.get("mission_id"),
        "mission_state": context.get("mission_state"),
        "diagnosis_id": context.get("recovery_diagnosis_id"),
        "budget_limit": budget_limit, "attempts_consumed": attempts,
    }


def _toll_eligibility(_proposal: Mapping, context: Mapping) -> dict:
    measures = context.get("composed_tree_measurements")
    proven = all((isinstance(measures, Mapping), bool(measures),
                  context.get("measurement_source") == "composed_tree"))
    return {
        "eligible": proven,
        "reason": ("composed_tree_measures_observed" if proven
                   else "composed_tree_measures_unproven"),
        "measurement_source": context.get("measurement_source"),
        "measurements": dict(measures) if isinstance(measures, Mapping) else None,
    }


def _fix_forward_eligibility(_proposal: Mapping, context: Mapping) -> dict:
    changed = _normalized_paths(context.get("changed_files") or ())
    test_file = all((len(changed) == 1, bool(changed),
                     changed[0].startswith("tests/test_") if changed else False,
                     changed[0].endswith(".py") if changed else False))
    proven = all((test_file, context.get("expectation_only") is True,
                  context.get("diff_evidence_source") == "harness"))
    return {
        "eligible": proven,
        "reason": ("single_test_expectation_only" if proven
                   else "single_test_expectation_edit_unproven"),
        "changed_files": list(changed),
        "expectation_only": context.get("expectation_only") is True,
        "diff_evidence_source": context.get("diff_evidence_source"),
    }


def _gate_repair_eligibility(proposal: Mapping, context: Mapping) -> dict:
    diagnosis = context.get("gate_diagnosis")
    target = proposal.get("target") or {}
    proven = all((
        isinstance(diagnosis, Mapping),
        isinstance(diagnosis, Mapping) and diagnosis.get("complete") is True,
        isinstance(diagnosis, Mapping)
        and diagnosis.get("disposition") == "queue_repair_work",
        isinstance(diagnosis, Mapping)
        and target.get("candidate_sha") == diagnosis.get("candidate_sha"),
        isinstance(diagnosis, Mapping)
        and target.get("verdict_digest") == diagnosis.get("verdict_digest"),
    ))
    return {
        "eligible": proven,
        "reason": ("complete_candidate_bound_gate_verdict" if proven
                   else "gate_verdict_unproven"),
        "candidate_sha": (
            diagnosis.get("candidate_sha")
            if isinstance(diagnosis, Mapping) else None),
        "verdict_digest": (
            diagnosis.get("verdict_digest")
            if isinstance(diagnosis, Mapping) else None),
    }


def _planning_answer_eligibility(proposal: Mapping, context: Mapping) -> dict:
    """The planner asked, nobody answered yet, and the reply names that
    exact conversation with a non-empty message: harness-observed facts."""
    target = proposal.get("target") or {}
    proven = all((
        context.get("planning_question_open") is True,
        context.get("idea_in_repository") is True,
        str(target.get("conversation_id") or "")
        == str(context.get("conversation_id") or ""),
        bool(str(target.get("message") or "").strip()),
    ))
    return {
        "eligible": proven,
        "reason": ("open_planning_question" if proven
                   else "planning_question_unproven"),
        "conversation_id": context.get("conversation_id"),
        "idea_id": context.get("idea_id"),
    }


_ELIGIBILITY_HANDLERS = {
    CLASS_DERIVED_IDEA: _derived_idea_eligibility,
    CLASS_PLAN_QUEUED: _plan_queued_eligibility,
    CLASS_PLANNING_ANSWER: _planning_answer_eligibility,
    CLASS_CORRECTIVE_REPLY: _corrective_reply_eligibility,
    CLASS_RETRY: _retry_eligibility,
    CLASS_TOLL_RERECORD: _toll_eligibility,
    CLASS_TEST_EXPECTATION_FIX_FORWARD: _fix_forward_eligibility,
    CLASS_GATE_REPAIR: _gate_repair_eligibility,
}


def eligibility(
    classification: Classification, proposal: Mapping[str, Any], *,
    context: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Return mechanical eligibility evidence for one classified proposal."""
    evidence: dict[str, Any] = {
        "eligible": False, "reason": "action_class_not_eligible_for_graduation"}
    if classification.band == BAND_DENIED:
        return {**evidence, "reason": "enforcement_core_edit_denied",
                "enforcement_paths": list(
                    classification.affected_enforcement_paths)}
    handler = _ELIGIBILITY_HANDLERS.get(classification.action_class)
    if classification.band != BAND_GRADUATING or handler is None:
        return evidence
    return handler(proposal, dict(context or {}))


def _nodes(graph, node_type: str, kind: str) -> list:
    return list(iter_select(graph, node_type, payload={'kind': kind}))


def _answers(graph, decision) -> list:
    return sorted(
        (node for _, node in graph.neighbors(
            decision.id, edge_type="answers", direction="in")
         if node.type == "Answer"),
        key=lambda node: node.id,
    )


def _published_in_order(graph, *identities):
    positions = publication_positions(graph, identities)
    values = [positions.get(identity) for identity in identities]
    return all(value is not None for value in values) and all(a < b for a, b in zip(values, values[1:]))


def _grant_answers(graph, decision):
    answers = _answers(graph, decision)
    positions = publication_positions(graph, [answer.id for answer in answers])
    return sorted(answers, key=lambda answer: positions[answer.id])


def _history_nodes(graph, node_type, *, after=None, before=None, **filters):
    bounds = publication_positions(graph, [identity for identity in (after, before) if identity])
    if any(identity and identity not in bounds for identity in (after, before)):
        return
    iterator = iter_select(graph, node_type, insertion_order=True, **filters)
    while page := list(islice(iterator, 1000)):
        positions = publication_positions(graph, [node.id for node in page])
        for node in page:
            position = positions[node.id]
            if after and position <= bounds[after]:
                return
            if not before or position < bounds[before]:
                yield node


def _same_trust_key(first: Mapping[str, Any], second: Mapping[str, Any]) -> bool:
    return all(
        first.get(key) == second.get(key)
        for key in ("trust_contract_version", "repository_identity",
                    "action_class", "trust_band")
    )


def delegated_grader_for(actor: object, owner_actor: str) -> bool:
    """True only for the stable grader/delegator identity contract."""
    delegated = (
        _DELEGATED_GRADER.fullmatch(actor) if isinstance(actor, str) else None)
    return bool(
        delegated is not None
        and delegated.group("delegator") == owner_actor
        and delegated.group("grader").casefold()
        != delegated.group("delegator").casefold())


def action_has_valid_authorization(
    graph, action_event, *, owner_actors: Iterable[str],
) -> bool:
    """Resolve and bind an ask-first action to its exact owner grant."""
    authorization_id = action_event.payload.get("authorization_id")
    decision = graph.get(authorization_id) \
        if isinstance(authorization_id, str) and authorization_id else None
    if not _authorization_binds_action(decision, action_event):
        return False
    allowed = set(owner_actors)
    return _owner_authorized_action(
        graph, decision, action_event, allowed)


# Decisions only a person on an owner channel may answer: the Brain's own
# proposals, its trust and goal ratifications, the delegation grant, and a
# harness proposal that touches safety policy.
OWNER_ONLY_DECISION_KINDS = frozenset({
    AUTHORIZATION_KIND, RATIFICATION_KIND, GOAL_RATIFICATION_KIND,
    RATIFICATION_GRANT_KIND,
    "operator_brain.goal_delegation",  # brain_delegation.KIND (imports this module)
    "operator_brain.maintenance_delegation",
    "harness.safety_proposal",  # harness_proposals.SAFETY_DECISION_KIND
})


def bind_ratification_evidence(brain, proposal, context, affected_paths, provenance):
    """Prepare immutable source bindings; status and proposal reads stay read-only."""
    if (provenance.get("authorization_mode") != "do_and_report"
            or provenance.get("action_class") not in CANDIDATE_BINDING_VERSIONS):
        return provenance
    goal = brain._intent_node()
    target = proposal.get("target") or {}
    candidate_id = context.get("mission_id") or target.get("idea_id") or target.get("conversation_id")
    candidate = brain.graph.get(str(candidate_id or ""))
    if goal is None or candidate is None:
        return provenance
    refs = {"goal": goal, "candidate": candidate}
    from .brain import OperatorBrain
    if candidate.id not in OperatorBrain._named_goal_target_ids(goal):
        targets = native_nodes(brain.graph, 'Event', payload={'kind': 'operator_brain.goal_target_added',
            'goal_id': goal.id, 'target_id': candidate.id, 'target_type': candidate.type,
            'repo_root': brain.repo_root, 'agent_role': 'operator', 'brain_epoch': 2},
            provenance={'creator': brain.actor}, limit=1, insertion_order=True)
        if not targets:
            return provenance
        refs["goal_target"] = targets[0]
    for label, key in (("diagnosis", "recovery_diagnosis_id"), ("evidence", "evidence_id")):
        if context.get(key):
            refs[label] = brain.graph.get(str(context[key]))
    if candidate.type == "Mission":
        states = native_nodes(brain.graph, 'Event', payload={
            'kind': 'workflow.transition', 'mission': candidate.id}, limit=1)
        refs["workflow"] = states[0] if states else None
    if any(node is None for node in refs.values()):
        return provenance
    return {**provenance, "ratification_candidate": {
            "kind": "operator_brain.ratification_candidate", "schema_version": 1,
            "goal_id": goal.id, "repo_root": brain.repo_root,
            "repository_identity": provenance.get("repository_identity"),
            "action_class": provenance.get("action_class"),
            "candidate_binding_version": CANDIDATE_BINDING_VERSIONS[provenance["action_class"]],
            "trust_contract_version": provenance.get("trust_contract_version"),
            "eligibility_rule": (provenance.get("eligibility") or {}).get("reason"),
            "required_ratifications": (provenance.get("trust_snapshot") or {}).get("required_ratifications"),
            "proposal": proposal, "context": context, "affected_paths": list(affected_paths),
            "refs": {key: {"id": node.id, "digest": node.digest} for key, node in refs.items()},
    }}


def effect_provenance(brain, provenance):
    """Publish the prepared observations only on the actual effect path."""
    result = dict(provenance)
    prepared = result.pop("ratification_candidate", None)
    if prepared is not None:
        with brain.graph.transaction() as tx:
            refs = [brain.graph.get(ref["id"]) for ref in prepared["refs"].values()]
            if all(node is not None for node in refs):
                evidence = tx.put_node("Event", prepared, {"creator": brain.actor})
                for node in refs:
                    tx.put_edge(evidence.id, node.id, "derived_from")
                result["ratification_evidence_id"] = evidence.id
    return result, result.get("goal_delegation")


def _ratification_evidence(graph, action_event):
    """Replay the candidate's own immutable sources, never a copied card offer."""
    from .mission import _authority_envelope_problems
    from .mission_contract import mission_contract
    from .repo_identity import normalize_origin
    payload = action_event.payload
    evidence = graph.get(str(payload.get("ratification_evidence_id") or ""))
    if (evidence is None or evidence.type != "Event" or not _published_in_order(graph, evidence.id, action_event.id)
            or evidence.provenance.get("creator") != OPERATOR_ACTOR
            or evidence.payload.get("kind") != "operator_brain.ratification_candidate"
            or evidence.payload.get("schema_version") != 1):
        return None
    ep = evidence.payload
    refs = ep.get("refs")
    if not isinstance(refs, dict) or not {"goal", "candidate"} <= refs.keys():
        return None
    nodes = {}
    for key, ref in refs.items():
        node = graph.get(str(ref.get("id") or "")) if isinstance(ref, dict) else None
        if node is None or node.digest != ref.get("digest") or not _published_in_order(graph, node.id, evidence.id):
            return None
        nodes[key] = node
    if {n.id for _, n in graph.neighbors(evidence.id, edge_type="derived_from", direction="out")} != {n.id for n in nodes.values()}:
        return None
    goal, candidate = nodes["goal"], nodes["candidate"]
    from .brain import OperatorBrain
    if candidate.id not in OperatorBrain._named_goal_target_ids(goal):
        target = nodes.get("goal_target")
        required = {"kind": "operator_brain.goal_target_added", "goal_id": goal.id,
            "target_id": candidate.id, "target_type": candidate.type, "repo_root": ep.get("repo_root"),
            "agent_role": "operator", "brain_epoch": 2}
        if (target is None or target.provenance.get("creator") != OPERATOR_ACTOR
                or any(target.payload.get(key) != value for key, value in required.items())):
            return None
    proposal, context = ep.get("proposal"), ep.get("context")
    if not isinstance(proposal, dict) or not isinstance(context, dict):
        return None
    contract = mission_contract(candidate.payload)
    repository = contract.repository
    origin = repository.values.get("origin") or repository.values.get("remote") or (
        "https://github.com/" + repository.slug if repository.slug else "")
    identity = normalize_origin(origin) or repository.root
    if (payload.get("standing_intent_id") != goal.id or ep.get("goal_id") != goal.id
            or (goal.payload.get("scope") or {}).get("repo_root") != ep.get("repo_root")
            or repository.root != ep.get("repo_root")
            or identity != ep.get("repository_identity")
            or any(ep.get(key) != payload.get(key) for key in ("repository_identity", "action_class", "trust_contract_version"))
            or any(proposal.get(key) != payload.get(key) for key in ("action", "target"))):
        return None
    # Full explicit candidate authority is required. Historical records without
    # it remain individually ratifiable; missing scope is never inferred.
    envelope = candidate.payload.get("authority_envelope")
    if not isinstance(envelope, dict) or _authority_envelope_problems(candidate.payload):
        return None
    paths = list(contract.writable_paths)
    if set(paths) != set(ep.get("affected_paths") or []):
        return None
    classification = classify_action(proposal, affected_paths=paths)
    if classification.action_class != payload.get("action_class") or classification.band != BAND_GRADUATING:
        return None
    if candidate.type == "Mission":
        workflow = nodes.get("workflow")
        if (workflow is None or workflow.payload.get("mission") != candidate.id
                or workflow.payload.get("kind") != "workflow.transition"
                or workflow.payload.get("state") != context.get("mission_state")
                or context.get("mission_id") != candidate.id):
            return None
    elif candidate.type == "Idea":
        if (context.get("idea_id") != candidate.id or context.get("idea_status") != candidate.payload.get("status")
                or context.get("idea_in_repository") is not True):
            return None
    else:
        return None
    if classification.action_class == CLASS_RETRY:
        diagnosis = nodes.get("diagnosis")
        if (diagnosis is None or diagnosis.provenance.get("creator") != OPERATOR_ACTOR
                or context.get("recovery_diagnosis") != diagnosis.payload
                or context.get("recovery_diagnosis_id") != diagnosis.id):
            return None
        attempts = sum(1 for event in _history_nodes(graph, 'Event',
            payload={'kind': ACTION_EVENT_KIND, 'action': proposal.get('action'), 'mission_id': candidate.id},
            provenance={'creator': OPERATOR_ACTOR}, before=evidence.id)
            if event.payload.get('status') == 'success')
        if context.get("recovery_attempts") != attempts:
            return None
    derived = eligibility(classification, proposal, context=context)
    if derived.get("eligible") is not True or derived != payload.get("eligibility"):
        return None
    return {"evidence": evidence, "goal": goal, "candidate": candidate,
            "authority_envelope": _candidate_authority(goal, candidate, ep.get("required_ratifications"))}


def _candidate_authority(goal, candidate, required):
    return {**(candidate.payload.get("authority_envelope") or {}),
        "goal_statement": goal.payload.get("statement"),
        "goal_scope": goal.payload.get("scope"),
        "candidate_scope": {key: candidate.payload.get(key) for key in
            ("writable_paths", "network", "included_scope", "excluded_scope", "limits")},
        "authorization_mode": "do_and_report", "ask_first": False,
        "trust_band": BAND_GRADUATING, "required_ratifications": required}


def ratification_grant_scope(
    graph, action_event, *, actor: str = OPERATOR_ACTOR, historical: bool = False,
) -> dict[str, Any] | None:
    """The exact scope one completed graduated action offers for a future
    ratification grant, or ``None`` when any binding is missing.

    Every field is read from the harness-authored action Event and the Goal
    it names -- never from a proposal or model-provided classification or
    scope assertion.
    """
    payload = action_event.payload
    proof = _ratification_evidence(graph, action_event)
    if proof is None:
        return None
    action_class = payload.get("action_class")
    binding_version = proof["evidence"].payload.get("candidate_binding_version")
    eligibility_rule = (payload.get("eligibility") or {}).get("reason")
    repository_identity = payload.get("repository_identity")
    trust_contract_version = payload.get("trust_contract_version")
    required_ratifications = (
        payload.get("trust_snapshot") or {}).get("required_ratifications")
    goal_id = payload.get("standing_intent_id")
    goal = (graph.get(goal_id)
            if isinstance(goal_id, str) and goal_id else None)
    if (payload.get("trust_band") != BAND_GRADUATING
            or payload.get("authorization_mode") != "do_and_report"
            or payload.get("ask_first") is not False
            or "goal_delegation" in payload
            or (payload.get("eligibility") or {}).get("eligible") is not True
            or binding_version is None
            or not isinstance(eligibility_rule, str) or not eligibility_rule
            or not isinstance(repository_identity, str)
            or not repository_identity
            or trust_contract_version != (1 if historical else CONTRACT_VERSION)
            or binding_version != (1 if historical else CANDIDATE_BINDING_VERSIONS.get(action_class))
            or type(required_ratifications) is not int
            or required_ratifications < 1
            or goal is None or goal.type != "Memory"
            or goal.provenance.get("creator") != actor
            or "standing-intent" not in (goal.payload.get("tags") or [])):
        return None
    return {
        "repository_identity": repository_identity,
        "repo_root": proof["evidence"].payload["repo_root"],
        "goal_id": goal.id,
        "goal_digest": goal.digest,
        "action_class": action_class,
        "trust_band": BAND_GRADUATING,
        # Every restriction that actually gates whether this action was
        # permitted to run without asking first: not just the three fixed
        # literals a valid offer always carries, but the live policy bar
        # ("required_ratifications") this action's own trust snapshot was
        # measured against. A later policy retune changes what "graduated"
        # means and must be able to invalidate the grant (see
        # ``_grant_invalid_reason``); the envelope is what makes that
        # comparable instead of silently assumed.
        "authority_envelope": {
            **proof["authority_envelope"],
            "authorization_mode": payload.get("authorization_mode"),
            "ask_first": payload.get("ask_first"),
            "trust_band": payload.get("trust_band"),
            "required_ratifications": required_ratifications,
        },
        "candidate_binding_version": binding_version,
        "trust_contract_version": trust_contract_version,
        "eligibility_rule": eligibility_rule,
    }


def _valid_grant_offer(offer: object) -> bool:
    """Structural check on one offered grant payload: complete, typed, and
    unambiguous. Never trusts partial or loosely-typed evidence."""
    if not isinstance(offer, Mapping) or set(offer) != {"scope", "expiry_seconds", "use_limit"}:
        return False
    scope = offer.get("scope")
    if not isinstance(scope, Mapping):
        return False
    for key in ("repository_identity", "goal_id", "goal_digest",
                "action_class", "eligibility_rule"):
        if not isinstance(scope.get(key), str) or not scope.get(key):
            return False
    if scope.get("trust_band") != BAND_GRADUATING:
        return False
    if (type(scope.get("trust_contract_version")) is not int
            or type(scope.get("candidate_binding_version")) is not int):
        return False
    envelope = scope.get("authority_envelope")
    if (not isinstance(envelope, Mapping)
            or envelope.get("authorization_mode") != "do_and_report"
            or envelope.get("ask_first") is not False
            or envelope.get("trust_band") != BAND_GRADUATING
            or type(envelope.get("required_ratifications")) is not int
            or envelope["required_ratifications"] < 1):
        return False
    # The grant is a fixed, non-negotiable offer: one hour, ten future
    # uses. A lifetime or limit of any other value is not "this offer" --
    # ordinary policy tuning can never widen or shrink it.
    if type(offer.get("expiry_seconds")) is not int or offer["expiry_seconds"] != 3600:
        return False
    if type(offer.get("use_limit")) is not int or offer["use_limit"] != 10:
        return False
    return True


def owner_authorization(answer) -> bool:
    """True only for a person's answer on an owner channel: the browser, or a
    device the owner marked. An Agent API token without the mark (the MCP
    bearer, an unmarked phone) records no channel and authorizes nothing.
    Found live 2026-09-08: the iPhone app answered a Brain proposal as
    ``legacy-agent`` and the proposal ran."""
    from . import brain_delegation as delegation
    creator = answer.provenance.get("creator")
    return (answer.provenance.get("channel") in delegation.OWNER_CHANNELS
            and delegation._owner_creator(creator, actor=OPERATOR_ACTOR))


def _authorization_binds_action(decision, action_event) -> bool:
    exact_fields = (
        "action", "target", "standing_intent_id", "mission_id",
        "mission_version", "world_digest", "eligibility", "trust_snapshot",
        "authorization_mode", "ask_first",
    )
    return bool(
        decision is not None
        and decision.type == "Decision"
        and decision.provenance.get("creator") == OPERATOR_ACTOR
        and action_event.provenance.get("creator") == OPERATOR_ACTOR
        and decision.payload.get("kind") == AUTHORIZATION_KIND
        and decision.id < action_event.id
        and all(decision.payload.get(key) == action_event.payload.get(key)
                for key in exact_fields)
        and _same_trust_key(decision.payload, action_event.payload))


def _owner_authorized_action(
    graph, decision, action_event, allowed: set[str],
) -> bool:
    return any(
        answer.payload.get("choice") == "authorize"
        and answer.provenance.get("creator") in allowed
        and owner_authorization(answer)
        and decision.id < answer.id < action_event.id
        for answer in _answers(graph, decision)
    )


def _qualifying_judgments(
    graph, repository_identity: str, action_class: str,
    *, before_id: str | None = None,
) -> list[tuple[str, str, str]]:
    """Return ``(order_id, kind, evidence_id)`` ratify/reverse judgments.

    ``graph.trust_judgment_pairs`` applies every kind/trust-key/creator
    predicate inside SQLite (a single joined query) before any row-count
    bound, replacing the O(Decisions x Events) nested Python scan this
    function used to run over the whole graph history -- an old qualifying
    judgment stays reconstructible no matter how much unrelated graph
    traffic was recorded after it. Its matched branch (each keyed action
    Event joined to the Decision its ``authorization_id`` names) is used
    directly. Its unmatched branch is a SQL ``NOT IN`` subquery, and one
    same-trust-key Event with no ``authorization_id`` -- the ubiquitous
    do-and-report action shape RATIFICATION_KIND decisions review --
    three-valued-logic-poisons that subquery to empty for every row, so the
    qualifying Decision set is enumerated directly here (also predicate-first,
    also unbounded) instead of trusting that branch's completeness.
    """
    pairs = graph.trust_judgment_pairs(
        repository_identity=repository_identity, action_class=action_class,
        trust_band=BAND_GRADUATING, trust_contract_version=CONTRACT_VERSION,
        decision_kinds=(AUTHORIZATION_KIND, RATIFICATION_KIND),
        action_kind=ACTION_EVENT_KIND, creator=OPERATOR_ACTOR)
    events_by_decision: dict[str, list] = {}
    for decision, event in pairs:
        if event is not None and (before_id is None or _published_in_order(graph, event.id, before_id)):
            events_by_decision.setdefault(decision.id, []).append(event)
    decision_rows = [{'id': node.id} for node in iter_select(graph, 'Decision',
        kinds=(AUTHORIZATION_KIND, RATIFICATION_KIND), provenance={'creator': OPERATOR_ACTOR},
        payload={'trust_contract_version': CONTRACT_VERSION, 'repository_identity': repository_identity,
                 'action_class': action_class, 'trust_band': BAND_GRADUATING}, newest_first=False)]

    judgments: list[tuple[str, str, str]] = []
    for row in decision_rows:
        decision = graph.get(row["id"])
        if decision is None or before_id is not None and not _published_in_order(graph, decision.id, before_id):
            continue
        payload = decision.payload
        answers = _judgment_answers(graph, decision, before_id)
        if payload.get("kind") == AUTHORIZATION_KIND:
            if any(answer.payload.get("choice") == "reject" for answer in answers):
                answer = next(answer for answer in reversed(answers)
                              if answer.payload.get("choice") == "reject")
                judgments.append((answer.id, "reverse", answer.id))
                continue
            authorizations = [answer for answer in answers
                              if answer.payload.get("choice") == "authorize"]
            if (not authorizations
                    or (payload.get("eligibility") or {}).get(
                        "eligible") is not True):
                continue
            outcomes = sorted(
                events_by_decision.get(decision.id, ()),
                key=lambda node: node.id)
            successful = next((event for event in outcomes
                               if event.payload.get("status") == "success"
                               and event.id > authorizations[-1].id
                               and _authorization_binds_action(decision, event)
                               and (before_id is None or _published_in_order(
                                   graph, decision.id, authorizations[-1].id, event.id, before_id))
                               and (event.payload.get("eligibility") or {}).get(
                                   "eligible") is True), None)
            if successful is not None:
                judgments.append((successful.id, "ratify", successful.id))
        elif payload.get("kind") == RATIFICATION_KIND:
            answer = answers[-1] if answers else None
            if answer is None:
                continue
            choice = answer.payload.get("choice")
            if choice == "reverse":
                judgments.append((answer.id, "reverse", answer.id))
            elif choice in ("ratify", "grant"):
                # "grant" both ratifies the exact action shown on the card
                # and (separately, see record_decision_answer) offers a
                # bounded future grant; it counts toward trust the same way
                # an ordinary ratify does.
                action_event = graph.get(str(payload.get("action_event_id") or ""))
                if (action_event is not None and action_event.type == "Event"
                        and action_event.provenance.get("creator")
                        == OPERATOR_ACTOR
                        and (payload.get("eligibility") or {}).get(
                            "eligible") is True
                        and action_event.payload.get("status") == "success"
                        and action_event.id < decision.id < answer.id
                        and (before_id is None or _published_in_order(
                            graph, action_event.id, decision.id, answer.id, before_id))
                        and _same_trust_key(payload, action_event.payload)
                        and (action_event.payload.get("eligibility") or {}).get(
                            "eligible") is True):
                    judgments.append((answer.id, "ratify", answer.id))
    judgments += _goal_judgments(graph, repository_identity, action_class, before_id=before_id)
    if before_id is not None:
        positions = publication_positions(graph, [row[0] for row in judgments])
        with graph.database.read_snapshot(graph.scope) as conn:
            native = {row['stream'].removeprefix('node:'): row['position'] for row in conn.execute(
                'SELECT stream,position FROM journal WHERE workspace_id=%s AND project_id=%s '
                'AND version=0 AND stream=ANY(%s)', (graph.scope.workspace, graph.project,
                [f'node:{identity}' for identity in (*positions, before_id)]))}
            if native.keys() != {*positions, before_id}:
                return []
            cutoff_position = native.pop(before_id)
            positions = native
            for row in conn.execute("SELECT e.src,max(j.position) AS position FROM graph_edges e JOIN journal j "
                "ON j.workspace_id=e.workspace_id AND j.project_id=e.project_id AND j.stream='edge:'||e.id "
                "AND j.version=0 WHERE e.workspace_id=%s AND e.project_id=%s AND e.type='answers' "
                "AND e.src=ANY(%s) AND j.position<%s GROUP BY e.src",
                (graph.scope.workspace, graph.project, list(positions), cutoff_position)):
                positions[row['src']] = max(positions[row['src']], row['position'])
        return sorted(judgments, key=lambda row: positions[row[0]])
    return sorted(judgments)


def _judgment_answers(graph, decision, before_id):
    if before_id is None:
        return _answers(graph, decision)
    cutoff = graph.get(before_id)
    if cutoff is None:
        return []
    answers = [node for edge, node in graph.neighbors(decision.id, edge_type='answers', direction='in')
        if node.type == 'Answer' and _published_in_order(graph, decision.id, node.id, before_id)
        and links_precede_node(graph, [edge], cutoff)]
    positions = publication_positions(graph, [node.id for node in answers])
    return sorted(answers, key=lambda node: positions[node.id])


def _goal_judgments(graph, repository_identity, action_class, *, before_id=None):
    """Owner-ordered, once-per-Goal credits from exact batch bindings."""
    from . import brain_delegation as delegation
    from .brain import BRAIN_EPOCH
    rows = [{'id': node.id} for node in iter_select(graph, 'Decision',
        payload={'kind': GOAL_RATIFICATION_KIND, 'repository_identity': repository_identity,
                 'trust_contract_version': CONTRACT_VERSION}, provenance={'creator': OPERATOR_ACTOR},
        newest_first=False)]
    candidates = []
    for row in rows:
        decision = graph.require(row["id"])
        if before_id is not None and not _published_in_order(graph, decision.id, before_id):
            continue
        payload = decision.payload
        classes, effects = payload.get("action_classes"), payload.get("effects")
        goal = graph.get(str(payload.get("goal_id") or ""))
        if (not isinstance(classes, list) or action_class not in classes
                or any(c not in delegation.ACTION_CLASSES for c in classes)
                or not isinstance(effects, list)
                or payload.get("brain_epoch") != BRAIN_EPOCH
                or payload.get("agent_role") != "operator"
                or not delegation._goal_identity(
                    goal, brain_epoch=BRAIN_EPOCH, actor=OPERATOR_ACTOR)
                or payload.get("goal_digest") != goal.digest
                or {n.id for _, n in graph.neighbors(
                    decision.id, edge_type="decides", direction="out")}
                != {goal.id}):
            continue
        answers = _judgment_answers(graph, decision, before_id)
        if len(answers) != 1:
            continue
        answer = answers[0]
        owner = answer.provenance.get("creator")
        choice = answer.payload.get("choice")
        if (choice not in {"ratify", "reverse"} or answer.id <= decision.id
                or owner != answer.payload.get("approver")
                # Ratification widens the Brain's own envelope; it stays a
                # cockpit act. A device token, even the owner's, never
                # ratifies (review 2026-09-07).
                or answer.provenance.get("channel") != delegation.OWNER_CHANNEL
                or not delegation._owner_creator(owner, actor=OPERATOR_ACTOR)
                or answer.payload.get("decision_id", decision.id) != decision.id
                or answer.payload.get("decision", decision.id) != decision.id
                or {n.id for _, n in graph.neighbors(
                    answer.id, edge_type="answers", direction="out")}
                != {decision.id}):
            continue
        grants = delegation._goal_ratification_grants(
            graph, goal, brain_epoch=BRAIN_EPOCH, actor=OPERATOR_ACTOR)
        owners = {a.provenance.get("creator") for g in grants
                  if g.payload.get("repository_identity") == repository_identity
                  and g.id < decision.id
                  and (a := delegation._owner_answer(
                      graph, g, actor=OPERATOR_ACTOR)) is not None}
        if not any(delegation.same_person(owner, o) for o in owners):
            continue
        batch = delegation.goal_ratification_batch(
            graph, goal=goal, brain_epoch=BRAIN_EPOCH,
            actor=OPERATOR_ACTOR, owner_actors=owners)
        if batch.get("repository_identity") != repository_identity:
            continue
        actual = {e["action_event_id"]: e for e in batch["effects"]}
        listed = [e for e in effects if isinstance(e, Mapping)
                  and e.get("action_class") == action_class]
        # Even reversals must refer to effects of this exact Goal/repository.
        if not listed or any(not _goal_effect_binding(
                graph, e, actual, payload, decision.id) for e in effects):
            continue
        if choice == "ratify" and not all(
                e.get("audit") is True
                and e.get("terminal_state") in SUCCESSFUL_GOAL_OUTCOMES
                and actual[e["action_event_id"]]["audit"] is True
                and actual[e["action_event_id"]]["terminal_state"] in SUCCESSFUL_GOAL_OUTCOMES
                for e in listed):
            continue
        candidates.append((answer.id, choice, goal.id))
    credited, judgments = set(), []
    for answer_id, choice, goal_id in sorted(set(candidates)):
        if choice == "ratify":
            if goal_id in credited:
                continue
            credited.add(goal_id)
        judgments.append((answer_id, choice, answer_id))
    return judgments


def _auto_ratified_by_grant(existing: list) -> bool:
    """True when a ratification card's only recorded answer is the grant
    consumption actor's automatic ratify -- never a person's own choice."""
    return (len(existing) == 1
            and existing[0].payload.get("choice") == "ratify"
            and existing[0].provenance.get("creator") == RATIFICATION_GRANT_ACTOR)


def decision_answer_closed(decision, choice, answered):
    """Only an automatic grant use may receive one later owner Reverse."""
    return bool(answered) and not (
        decision.payload.get("kind") == RATIFICATION_KIND and choice == "reverse"
        and _auto_ratified_by_grant([node for _, node in answered]))


def record_decision_answer(graph, decision, choice, approver, channel, note=None):
    """Record an answer; keep Goal ratification and grant creation atomic.

    A ratification card the grant already answered automatically is the one
    exception to "answered is closed": its owner can still reverse trust for
    that exact action, on top of (never in place of) the automatic answer.
    The caller has already checked ``note``; it joins the Answer payload only
    when one was given, so an answer without a note stays byte-identical.
    """
    is_goal = decision.payload.get("kind") == GOAL_RATIFICATION_KIND
    is_grant_choice = (
        decision.payload.get("kind") == RATIFICATION_KIND and choice == "grant")
    # Learned guidance can propose an answer, but cannot mark its author as
    # the owner. Reuse the channel/actor boundary even for direct callers.
    if (decision.payload.get("kind") in OWNER_ONLY_DECISION_KINDS
            and not owner_authorization(SimpleNamespace(
                provenance={"creator": approver, "channel": channel}))):
        raise MissionGradeError("decision.owner_channel_required", decision.id)
    from . import approval_binding
    with graph.transaction() as transaction:
        existing = _answers(graph, decision)
        is_grant_reversal = (decision.payload.get("kind") == RATIFICATION_KIND
                            and choice == "reverse" and _auto_ratified_by_grant(existing))
        if existing and not is_grant_reversal:
            raise MissionGradeError("decision.already_answered", decision.id)
        approval_binding.require_answerable(decision)
        answer = graph.put_node("Answer", {"choice": choice, "approver": approver,
            **({"offer_digest": content_digest(decision.payload.get("grant_offer"))}
               if is_grant_choice else {}),
            **({"note": note} if note is not None else {})},
                                {"creator": approver, "channel": channel})
        graph.put_edge(answer.id, decision.id, "answers")
        if is_grant_reversal:
            if not owner_authorization(answer):
                raise MissionGradeError(
                    "brain.ratification.reversal_requires_owner_channel",
                    decision.id)
            # No dedicated "reversal of" edge type exists; a newer Answer
            # overriding an older one for the same Decision is exactly what
            # "supersedes" already means elsewhere in this graph (Memory,
            # Decision, Idea version chains), so it is reused here rather
            # than adding a new edge type for one card kind.
            graph.put_edge(answer.id, existing[0].id, "supersedes")
        if is_goal and choice == "ratify":
            payload = decision.payload
            for action_class in set(payload.get("action_classes") or []):
                judgments = _goal_judgments(
                    graph, payload.get("repository_identity"), action_class)
                if (answer.id, "ratify", answer.id) in judgments:
                    effects = [e for e in payload.get("effects", [])
                               if isinstance(e, Mapping)
                               and e.get("action_class") == action_class]
                    _record_listed_keep_grades(graph, effects, approver, transaction)
        if is_grant_choice:
            _create_ratification_grant(graph, transaction, decision, answer)
        return answer


def _create_ratification_grant(graph, transaction, decision, answer):
    """Record the owner's grant as its own append-only Decision/Answer pair,
    bound to the exact scope offered on ``decision``, then apply it to
    whatever matching pending cards are already open."""
    offer = decision.payload.get("grant_offer")
    if not _valid_grant_offer(offer):
        raise MissionGradeError(
            "brain.ratification.grant_offer_missing", decision.id)
    if not owner_authorization(answer):
        raise MissionGradeError(
            "brain.ratification.grant_requires_owner_channel", decision.id)
    action_event = graph.get(str(decision.payload.get("action_event_id") or ""))
    if action_event is None or action_event.type != "Event":
        raise MissionGradeError(
            "brain.ratification.grant_action_missing", decision.id)
    fresh_scope = _grant_candidate_scope(graph, decision)
    changed = (fresh_scope != offer["scope"] or (fresh_scope or {}).get("authority_envelope", {}).get(
        "required_ratifications") != policy_mod.get_int("brain.trust.required_ratifications"))
    anchor = SimpleNamespace(id=action_event.id, payload={"scope": offer["scope"],
                             "origin_action_event_id": action_event.id})
    if changed or _grant_disqualified_before(graph, anchor, answer.id):
        # The offer no longer matches freshly harness-derived facts (a
        # contract or binding-rule change landed between card-open and
        # this answer): the exact offered payload is no longer honest.
        raise MissionGradeError(
            "brain.ratification.grant_offer_stale", decision.id)
    now = _parse_time(answer.created_at)
    expires_at = now + timedelta(seconds=offer["expiry_seconds"])
    grant = transaction.put_node("Decision", {
        "kind": RATIFICATION_GRANT_KIND,
        "scope": dict(offer["scope"]),
        "use_limit": offer["use_limit"],
        "granted_at": _grade_timestamp(now),
        "expires_at": _grade_timestamp(expires_at),
        "origin_decision_id": decision.id,
        "origin_answer_id": answer.id,
        "origin_decision_digest": decision.digest,
        "offer_digest": content_digest(offer),
        "origin_action_event_id": decision.payload.get("action_event_id"),
        "title": "Future ratification grant",
        "question": "Owner-granted future ratification for one exact scope.",
        "options": [],
    }, {"creator": answer.provenance.get("creator")})
    transaction.put_edge(grant.id, decision.id, "derived_from")
    grant_answer = transaction.put_node("Answer", {
        "choice": "grant", "approver": answer.payload.get("approver"),
        "origin_answer_id": answer.id, "offer_digest": content_digest(offer),
    }, {"creator": answer.provenance.get("creator"),
        "channel": answer.provenance.get("channel")})
    transaction.put_edge(grant_answer.id, grant.id, "answers")
    transaction.put_edge(grant_answer.id, answer.id, "derived_from")
    _apply_ratification_grant_locked(graph, transaction, grant)
    return grant


def _record_listed_keep_grades(graph, effects, owner: str, transaction) -> None:
    """Record one keep grade per listed MERGED mission; never rewrite."""
    actor = (
        f"{GOAL_RATIFICATION_GRADER}, delegated by {owner} (grading)")
    seen: set[str] = set()
    for effect in effects:
        if not isinstance(effect, Mapping):
            continue
        if effect.get("terminal_state") != "MERGED":
            continue
        mission_id = effect.get("mission_id")
        if (not isinstance(mission_id, str) or not mission_id
                or mission_id in seen):
            continue
        if _mission_terminal_state(graph, mission_id) != "MERGED":
            continue
        seen.add(mission_id)
        try:
            record_mission_grade(
                graph, mission_id, "keep", actor,
                GOAL_RATIFICATION_GRADE_REASONING, _transaction=transaction)
        except MissionGradeError:
            continue


def _goal_effect_binding(graph, effect, actual, payload, decision_id):
    if not isinstance(effect, Mapping):
        return False
    event_id = effect.get("action_event_id")
    if not isinstance(event_id, str) or event_id not in actual or event_id >= decision_id:
        return False
    event = graph.require(event_id)
    binding = event.payload.get("goal_delegation")
    return bool(isinstance(binding, Mapping)
                and all(binding.get(k) == payload.get(k) for k in (
                    "goal_id", "goal_digest", "repository_identity"))
                and effect.get("action_class") in payload["action_classes"]
                and all(effect.get(k) == actual[event_id].get(k)
                        for k in ("action_class", "mission_id")))


def trust_snapshot(
    graph, repository_identity: str, action_class: str, *,
    required_ratifications: int = 3,
    before_id: str | None = None,
) -> dict[str, Any]:
    """Rebuild one repository/action-class trust snapshot from graph facts."""
    if type(required_ratifications) is not int or required_ratifications < 1:
        raise ValueError("required_ratifications must be a positive integer")
    streak = 0
    ratifications: list[str] = []
    last_reversal = None
    for _, judgment, evidence_id in _qualifying_judgments(
            graph, repository_identity, action_class, before_id=before_id):
        if judgment == "reverse":
            streak = 0
            ratifications = []
            last_reversal = evidence_id
        else:
            streak += 1
            ratifications.append(evidence_id)
    return {
        "required_ratifications": required_ratifications,
        "consecutive_ratifications": streak,
        "ratification_progress": f"{streak}/{required_ratifications} ratifications",
        "graduated": streak >= required_ratifications,
        "ratification_ids": ratifications,
        "last_reversal_id": last_reversal,
    }


def authorization_mode(
    classification: Classification, eligibility_evidence: Mapping[str, Any],
    snapshot: Mapping[str, Any],
) -> str:
    """Choose the gate mode; every uncertain case is ask-first."""
    if classification.band in {BAND_DENIED, BAND_NEVER_GRADUATING,
                               BAND_UNKNOWN}:
        return "ask_first"
    if classification.band == BAND_NON_OPERATIONAL:
        return "do_and_report"
    if (classification.band == BAND_GRADUATING
            and eligibility_evidence.get("eligible") is True
            and snapshot.get("graduated") is True):
        return "do_and_report"
    return "ask_first"


def provenance(
    classification: Classification, repository_identity: str,
    eligibility_evidence: Mapping[str, Any], snapshot: Mapping[str, Any],
    mode: str,
) -> dict[str, Any]:
    return {
        "trust_contract_version": CONTRACT_VERSION,
        "action_class": classification.action_class,
        "trust_band": classification.band,
        "repository_identity": repository_identity,
        "eligibility": dict(eligibility_evidence),
        "trust_snapshot": dict(snapshot),
        "authorization_mode": mode,
        "ask_first": mode == "ask_first",
    }


def _parse_time(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _grade_time(value: datetime | None) -> datetime:
    current = value or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    return current.astimezone(timezone.utc)


def _grade_timestamp(value: datetime) -> str:
    return value.isoformat().replace("+00:00", "Z")


def _mission_terminal_state(graph, mission_id: str) -> str | None:
    mission = graph.get(mission_id)
    if mission is None or mission.type != "Mission":
        raise MissionGradeError("brain.grade.mission_not_found", mission_id)
    transitions = [
        node for _, node in graph.neighbors(
            mission_id, edge_type="produced", direction="out")
        if (node.type == "Event"
            and node.payload.get("kind") == "workflow.transition"
            and node.payload.get("mission") == mission_id)
    ]
    latest = max(transitions, key=lambda node: node.id, default=None)
    return str(latest.payload.get("state") or "") if latest else None


def _validate_grade_reasoning(reasoning: object) -> str:
    if not isinstance(reasoning, str) or not reasoning.strip():
        raise MissionGradeError("brain.grade.reasoning_required")
    normalized = reasoning.strip()
    if "\n" in normalized or "\r" in normalized:
        raise MissionGradeError(
            "brain.grade.reasoning_invalid", "reasoning must be one sentence")
    endings = re.findall(r"[.!?](?=\s|$)", normalized)
    if len(endings) > 1 or re.search(r"[.!?]\s+\S", normalized):
        raise MissionGradeError(
            "brain.grade.reasoning_invalid", "reasoning must be one sentence")
    return normalized


def mission_grade_view(node) -> dict[str, str]:
    """Return the stable grade fields shared by recording and read routes."""
    payload = node.payload
    return {
        "mission_id": str(payload["mission_id"]),
        "verdict": str(payload["verdict"]),
        "actor": str(payload["actor"]),
        "reasoning": str(payload["reasoning"]),
        "recorded_at": str(payload["recorded_at"]),
    }


def record_mission_grade(
    graph, mission_id: str, verdict: str, actor: str, reasoning: str, *,
    now: datetime | None = None, _transaction=None,
):
    """Append or return one delegated grade per ``(mission_id, actor)``.

    The terminal-state observation, idempotency lookup, and append share one
    graph transaction. A repeated grade therefore cannot race another caller
    into appending a second fact for the same delegated grader.
    """
    delegated = (
        _DELEGATED_GRADER.fullmatch(actor) if isinstance(actor, str) else None)
    if (delegated is None
            or delegated.group("grader").casefold()
            == delegated.group("delegator").casefold()):
        raise MissionGradeError("brain.grade.actor_not_delegated", actor)
    if verdict not in {"keep", "reject"}:
        raise MissionGradeError("brain.grade.verdict_invalid", verdict)
    normalized_reasoning = _validate_grade_reasoning(reasoning)
    recorded = _grade_time(now)
    with graph.transaction() if _transaction is None else nullcontext(_transaction) as transaction:
        state = _mission_terminal_state(graph, mission_id)
        if state not in FINAL_STATES:
            raise MissionGradeError(
                "brain.grade.mission_not_terminal",
                {"mission_id": mission_id, "state": state})
        existing = next((
            node for node in _nodes(graph, "Event", MISSION_GRADE_KIND)
            if (node.payload.get("kind") == MISSION_GRADE_KIND
                and node.payload.get("mission_id") == mission_id
                and node.payload.get("actor") == actor)
        ), None)
        if existing is not None:
            return existing
        grade = transaction.put_node("Event", {
            "kind": MISSION_GRADE_KIND,
            "trust_contract_version": CONTRACT_VERSION,
            "mission_id": mission_id,
            "verdict": verdict,
            "actor": actor,
            "reasoning": normalized_reasoning,
            "recorded_at": _grade_timestamp(recorded),
        }, {"creator": actor})
        transaction.put_edge(mission_id, grade.id, "produced")
        return grade


def weekly_grades(
    graph, *, now: datetime | None = None,
) -> list[dict[str, str]]:
    """Pure graph-derived projection of grades in the trailing seven days."""
    current = _grade_time(now)
    cutoff = current - timedelta(days=7)
    selected = []
    for node in _nodes(graph, "Event", MISSION_GRADE_KIND):
        payload = node.payload
        if (payload.get("kind") != MISSION_GRADE_KIND
                or payload.get("trust_contract_version") != CONTRACT_VERSION):
            continue
        recorded = _parse_time(payload.get("recorded_at"))
        if recorded is None:
            continue
        if recorded.tzinfo is None:
            recorded = recorded.replace(tzinfo=timezone.utc)
        recorded = recorded.astimezone(timezone.utc)
        if cutoff <= recorded <= current:
            selected.append((recorded, node.id, mission_grade_view(node)))
    return [view for _, _, view in sorted(selected)]


def reconcile_auto_ratifications(
    graph, *, now: datetime | None = None, actor: str = AUTO_RATIFY_ACTOR,
) -> list[str]:
    """Append policy-attributed Answers for matured, bound outcomes.

    The window is read from each Decision, never from current policy, so a
    later settings change cannot bless an older completion.
    """
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    created: list[str] = reconcile_ratification_grants(graph, now=current)
    for decision in _nodes(graph, "Decision", RATIFICATION_KIND):
        payload = decision.payload
        if (payload.get("kind") != RATIFICATION_KIND
                or payload.get("trust_contract_version") != CONTRACT_VERSION
                or payload.get("trust_band") != BAND_GRADUATING
                or decision.provenance.get("creator") != OPERATOR_ACTOR
                or (payload.get("eligibility") or {}).get("eligible") is not True):
            continue
        if _answers(graph, decision):
            continue
        window = payload.get("auto_ratify_window_seconds")
        if type(window) is not int or window <= 0:
            continue
        action_event = graph.get(str(payload.get("action_event_id") or ""))
        if (action_event is None or action_event.type != "Event"
                or action_event.provenance.get("creator") != OPERATOR_ACTOR
                or action_event.payload.get("status") != "success"
                or action_event.payload.get("trust_contract_version")
                != CONTRACT_VERSION
                or action_event.id >= decision.id
                or not _same_trust_key(payload, action_event.payload)
                or (action_event.payload.get("eligibility") or {}).get(
                    "eligible") is not True):
            continue
        completed = _parse_time(action_event.created_at)
        if completed is None or (current - completed).total_seconds() < window:
            continue
        answer = graph.put_node("Answer", {
            "choice": "ratify", "approver": actor,
            "kind": "operator_brain.trust_auto_ratification",
            "policy_key": "brain.trust.auto_ratify_window_seconds",
            "bound_window_seconds": window,
            "action_event_id": action_event.id,
        }, {"creator": actor})
        graph.put_edge(answer.id, decision.id, "answers")
        created.append(answer.id)
    return created


def _active_ratification_grants(graph) -> list:
    """Every owner-created grant Decision, each with exactly one grant
    Answer (the pair this module always creates them as)."""
    grants = []
    for decision in _nodes(graph, "Decision", RATIFICATION_GRANT_KIND):
        if decision.payload.get("kind") != RATIFICATION_GRANT_KIND:
            continue
        answers = _answers(graph, decision)
        if len(answers) == 1 and answers[0].payload.get("choice") == "grant":
            grants.append(decision)
    return grants


def _grant_batch_consumption_records(graph, grant) -> list[tuple[Any, str]]:
    """Raw use claims in publication order; retain duplicates for rejection."""
    records: list[tuple[Any, str]] = []
    for answer in iter_select(graph, "Answer", payload={"grant_id": grant.id},
                              insertion_order=True, newest_first=False):
        decisions = [node for _, node in graph.neighbors(answer.id, edge_type="answers", direction="out")]
        action = decisions[0].payload.get("action_event_id") if len(decisions) == 1 else ""
        records.append((answer, str(action or "")))
    return records


def _grant_batch_consumed_action_event_ids(graph, grant) -> set[str]:
    """Distinct actions the grant's batch consumption has ratified so far --
    never the origin action, which ratifies for free (see finding 4/13)."""
    return {action_event_id for _answer, action_event_id
            in _grant_batch_consumption_records(graph, grant)}


def _grant_consumed_action_event_ids(graph, grant) -> set[str]:
    """Every action Event this grant has ratified: the origin card's own
    action (free, not counted against ``use_limit``) plus every distinct
    action its batch consumption has answered."""
    consumed = _grant_batch_consumed_action_event_ids(graph, grant)
    origin = grant.payload.get("origin_action_event_id")
    if isinstance(origin, str) and origin:
        consumed = {*consumed, origin}
    return consumed


def _grant_candidate_scope(graph, decision, *, historical=False):
    """The candidate card's actual, freshly re-derived scope -- loaded from
    its own action Event, never from the card's stored (and therefore
    merely copied) ``grant_offer`` field. A candidate whose action Event is
    missing, was not the harness's own, or is no longer mechanically
    eligible re-derives to ``None`` and can never be consumed, regardless of
    what the card's own offer claims."""
    action_event_id = decision.payload.get("action_event_id")
    action_event = graph.get(str(action_event_id or ""))
    if (action_event is None or action_event.type != "Event"
            or action_event.payload.get("kind") != ACTION_EVENT_KIND
            or action_event.provenance.get("creator") != OPERATOR_ACTOR
            or action_event.payload.get("status") != "success"):
        return None
    if (decision.provenance.get("creator") != OPERATOR_ACTOR
            or not _published_in_order(graph, action_event.id, decision.id)
            or not _same_trust_key(decision.payload, action_event.payload)
            or [node.id for _, node in graph.neighbors(decision.id, edge_type="decides", direction="out")] != [action_event.id]):
        return None
    return ratification_grant_scope(graph, action_event, historical=historical)


def _pending_grant_candidates(graph, grant, *, consumed: set[str] | None = None) -> list:
    """Open (unanswered) ratification cards whose actual, freshly re-derived
    scope matches the grant's pinned scope, oldest first -- the
    deterministic order batching falls back to when capacity cannot cover
    them all. A card retaining a copied ``grant_offer`` that matches is not
    enough on its own; its live action-Event evidence must match too."""
    scope = grant.payload.get("scope") or {}
    consumed = (consumed if consumed is not None
                else _grant_consumed_action_event_ids(graph, grant))
    origin_decision_id = grant.payload.get("origin_decision_id")
    candidates = []
    for decision in _nodes(graph, "Decision", RATIFICATION_KIND):
        if (decision.payload.get("kind") != RATIFICATION_KIND
                or decision.id == origin_decision_id
                or _answers(graph, decision)):
            continue
        action_event_id = decision.payload.get("action_event_id")
        if not isinstance(action_event_id, str) or action_event_id in consumed:
            continue
        if _grant_candidate_scope(graph, decision) != scope:
            continue
        candidates.append(decision)
    positions = publication_positions(graph, [node.id for node in candidates])
    candidates.sort(key=lambda node: positions[node.id])
    return candidates


def _grant_consent_valid(graph, grant, *, before_id=None) -> bool:
    """The grant's own consent chain, loaded and cross-checked from append-
    only graph evidence rather than trusted because the grant node exists:
    an owner-authorized ``grant`` Answer on an origin ratification card
    (linked to this grant by both the stored id and the ``derived_from``
    edge) offering exactly this scope, and the grant's own Answer pair,
    also owner-authorized, in the right temporal order. Any missing,
    ambiguous, forged, or altered link refuses -- ordinary Ratify,
    historical answers, and policy settings never reach this far because
    they never produce a grant node at all.
    """
    if grant.type != "Decision" or grant.payload.get("kind") != RATIFICATION_GRANT_KIND:
        return False
    stored = graph.get(grant.id)
    if (stored is None or stored.digest != grant.digest or stored.payload != grant.payload
            or stored.provenance != grant.provenance):
        return False
    origin = graph.get(str(grant.payload.get("origin_decision_id") or ""))
    if (origin is None or origin.type != "Decision"
            or origin.payload.get("kind") != RATIFICATION_KIND
            or origin.provenance.get("creator") != OPERATOR_ACTOR
            or origin.digest != grant.payload.get("origin_decision_digest")):
        return False
    if [node.id for _, node in graph.neighbors(
            grant.id, edge_type="derived_from", direction="out")] != [origin.id]:
        return False
    if [node.id for node in _history_nodes(graph, "Decision", before=before_id,
            payload={"kind": RATIFICATION_GRANT_KIND})
            if node.payload.get("origin_decision_id") == origin.id
            ] != [grant.id]:
        return False
    origin_answers = [a for a in _grant_answers(graph, origin)
                      if before_id is None or a.id == before_id or _published_in_order(graph, a.id, before_id)]
    if (len(origin_answers) != 1
            or origin_answers[0].payload.get("choice") != "grant"
            or not owner_authorization(origin_answers[0])):
        return False
    offer = origin.payload.get("grant_offer")
    if (not _valid_grant_offer(offer) or offer["scope"] != grant.payload.get("scope")
            or _grant_candidate_scope(graph, origin, historical=True) != offer["scope"]):
        return False
    consent = origin_answers[0]
    owner = consent.provenance.get("creator")
    if (grant.payload.get("origin_answer_id") != consent.id
            or grant.payload.get("origin_action_event_id") != origin.payload.get("action_event_id")
            or grant.provenance.get("creator") != owner
            or consent.payload.get("approver") != owner
            or consent.payload.get("offer_digest") != content_digest(offer)
            or grant.payload.get("offer_digest") != content_digest(offer)):
        return False
    if [node.id for _, node in graph.neighbors(consent.id, edge_type="answers", direction="out")] != [origin.id]:
        return False
    grant_answers = [a for a in _grant_answers(graph, grant)
                     if before_id is None or a.id == before_id or _published_in_order(graph, a.id, before_id)]
    if (len(grant_answers) != 1
            or grant_answers[0].payload.get("choice") != "grant"
            or not owner_authorization(grant_answers[0])):
        return False
    derived = grant_answers[0]
    if (derived.provenance != consent.provenance
            or derived.payload.get("approver") != owner
            or derived.payload.get("origin_answer_id") != consent.id
            or derived.payload.get("offer_digest") != content_digest(offer)
            or not _published_in_order(graph, origin.id, consent.id, grant.id, derived.id)
            or [node.id for _, node in graph.neighbors(
                derived.id, edge_type="derived_from", direction="out")] != [consent.id]):
        return False
    if [node.id for _, node in graph.neighbors(derived.id, edge_type="answers", direction="out")] != [grant.id]:
        return False
    if type(grant.payload.get("use_limit")) is not int or grant.payload["use_limit"] != 10:
        return False
    granted_at = _parse_time(grant.payload.get("granted_at"))
    expires_at = _parse_time(grant.payload.get("expires_at"))
    answered_at = _parse_time(origin_answers[0].created_at)
    if granted_at is None or expires_at is None or answered_at is None:
        return False
    if granted_at != answered_at:
        return False
    if expires_at - granted_at != timedelta(seconds=3600):
        return False
    times = [_parse_time(node.created_at) for node in (origin, consent, grant, derived)]
    if any(value is None for value in times) or times != sorted(times):
        return False
    return True


def _grant_invalid_reason(graph, grant) -> str | None:
    """Why a grant can no longer be used, or ``None`` while it still holds.

    Every check reads live, permanent graph facts (or the current code-level
    contract/binding-rule constants); nothing here is a stored flag that a
    later value could flip back.
    """
    scope = grant.payload.get("scope") or {}
    if _grant_disqualified_before(graph, grant, None):
        return "recorded_context_changed"
    action_class = scope.get("action_class")
    if scope.get("trust_contract_version") != CONTRACT_VERSION:
        return "trust_contract_version_changed"
    if CANDIDATE_BINDING_VERSIONS.get(action_class) != scope.get(
            "candidate_binding_version"):
        return "candidate_binding_rules_changed"
    live_required = policy_mod.get_int("brain.trust.required_ratifications")
    if (scope.get("authority_envelope") or {}).get(
            "required_ratifications") != live_required:
        return "trust_policy_changed"
    goal = graph.get(str(scope.get("goal_id") or ""))
    if goal is None or goal.digest != scope.get("goal_digest"):
        return "goal_revision_changed"
    return None


def _grant_consumed_mission_ids(graph, delegation, grant, *, before_id=None) -> set[str]:
    """Missions behind every action this grant has consumed so far --
    shared by the live invalidation check and the audit's ordered replay."""
    consumed_missions: set[str] = set()
    actions = {action for answer, action in _grant_batch_consumption_records(graph, grant)
               if before_id is None or _published_in_order(graph, answer.id, before_id)}
    actions.add(grant.payload.get("origin_action_event_id"))
    for action_event_id in actions:
        event = graph.get(action_event_id)
        if event is None:
            continue
        mission = delegation._effect_mission(graph, event)
        if mission is not None:
            consumed_missions.add(mission.id)
    return consumed_missions


def _grant_disqualified_before(graph, grant, cutoff_id: str) -> bool:
    revoked = _grant_revocation(graph, grant)
    return bool(revoked and (cutoff_id is None or _published_in_order(graph, revoked.id, cutoff_id))) \
        or _grant_context_disqualified_before(graph, grant, cutoff_id)


def _grant_context_disqualified_before(graph, grant, cutoff_id: str) -> bool:
    """True if graph-recorded evidence -- a relevant reversal, an adverse
    grade on a mission this grant covered, or the bound goal being
    superseded -- disqualifies the grant strictly before ``cutoff_id``.

    Replayed directly from ordered graph facts every time the audit asks,
    never from the cached ``RATIFICATION_GRANT_INVALIDATED_KIND`` Event: a
    later invalidation must not be able to also erase the historical
    provability of an earlier, genuinely valid use recorded before it.
    """
    from . import brain_delegation as delegation
    scope = grant.payload.get("scope") or {}
    action_class = scope.get("action_class")
    repository_identity = scope.get("repository_identity")
    goal = graph.get(str(scope.get("goal_id") or ""))
    if goal is not None:
        for _edge, node in graph.neighbors(
                goal.id, edge_type="supersedes", direction="in"):
            if cutoff_id is None or _published_in_order(graph, node.id, cutoff_id):
                return True
    for answer in _history_nodes(graph, 'Answer', after=grant.id, before=cutoff_id, payload={'choice': 'reverse'}):
        if owner_authorization(answer):
            for _, decision in graph.neighbors(answer.id, edge_type='answers', direction='out'):
                if (decision.payload.get('kind') == RATIFICATION_KIND
                        and decision.provenance.get('creator') == OPERATOR_ACTOR
                        and decision.payload.get('repository_identity') == repository_identity
                        and decision.payload.get('action_class') == action_class):
                    return True
    for event in _history_nodes(graph, 'Event', after=grant.id, before=cutoff_id,
                               kinds=(policy_mod.EVENT_KIND, 'operator_brain.ratification_candidate')):
        ep = event.payload
        if ep.get('kind') == policy_mod.EVENT_KIND:
            if (ep.get('key') == 'brain.trust.required_ratifications'
                    and ep.get('new') != scope['authority_envelope']['required_ratifications']):
                return True
        elif (event.provenance.get('creator') == OPERATOR_ACTOR
                and ep.get('goal_id') == scope.get('goal_id')
                and ep.get('repo_root') == scope.get('repo_root')
                and ep.get('action_class') == action_class):
            if any(ep.get(key) != scope.get(key) for key in
                   ('repository_identity', 'trust_contract_version', 'candidate_binding_version', 'eligibility_rule')):
                return True
            refs = ep.get('refs') or {}
            candidate = graph.get(str((refs.get('candidate') or {}).get('id') or ''))
            observed_goal = goal  # The event header already binds this exact goal.
            if (candidate is None or observed_goal is None
                    or observed_goal.digest != scope.get('goal_digest')
                    or _candidate_authority(observed_goal, candidate, ep.get('required_ratifications'))
                    != scope.get('authority_envelope')):
                return True
    consumed_missions = _grant_consumed_mission_ids(graph, delegation, grant, before_id=cutoff_id)
    if consumed_missions:
        for event in _history_nodes(graph, "Event", after=grant.id, before=cutoff_id, payload={"kind": MISSION_GRADE_KIND}):
            if (event.payload.get("verdict") == "reject"
                    and event.payload.get("mission_id") in consumed_missions):
                return True
    return False


def _grant_invalidation_recorded(graph, grant) -> bool:
    for event in _nodes(graph, "Event", RATIFICATION_GRANT_INVALIDATED_KIND):
        if event.payload.get("grant_id") == grant.id:
            return True
    return False


def _ensure_grant_invalidated(graph, grant, reason: str) -> None:
    """Durably record an invalidation once; replaying it (or a later value
    that happens to match again) can never revive the grant."""
    if _grant_invalidation_recorded(graph, grant):
        return
    graph.put_node("Event", {
        "kind": RATIFICATION_GRANT_INVALIDATED_KIND,
        "grant_id": grant.id, "reason": reason,
    }, {"creator": RATIFICATION_GRANT_ACTOR})


def _grant_revocation(graph, grant):
    return next(iter(iter_select(graph, "Event", payload={
        "kind": RATIFICATION_GRANT_INVALIDATED_KIND, "grant_id": grant.id,
        "reason": "owner_revoked"})), None)


def revoke_ratification_grant(graph, grant_id: str, actor: str):
    """Permanently revoke a grant, serialized against consumption; repeat safely."""
    with graph.transaction() as transaction:
        grant = graph.get(grant_id)
        if grant is None:
            raise MissionGradeError("brain.ratification.grant_not_found", grant_id)
        if grant.type != "Decision" or grant.payload.get("kind") != RATIFICATION_GRANT_KIND:
            raise MissionGradeError("brain.ratification.not_a_grant", grant_id)
        event = _grant_revocation(graph, grant)
        if event is None:
            event = transaction.put_node("Event", {
                "kind": RATIFICATION_GRANT_INVALIDATED_KIND,
                "grant_id": grant.id, "reason": "owner_revoked",
            }, {"creator": actor})
        return {"grant_id": grant.id, "active": False,
                "invalidation_reason": "owner_revoked", "invalidation_id": event.id}


def _grant_listing_reason(graph, grant, active, uses, now):
    revoked = _grant_revocation(graph, grant)
    if revoked is not None:
        return "owner_revoked"
    events = list(iter_select(graph, "Event", payload={
        "kind": RATIFICATION_GRANT_INVALIDATED_KIND, "grant_id": grant.id}))
    if events:
        return events[0].payload.get("reason")
    if active:
        return None
    expires = _parse_time(grant.payload.get("expires_at"))
    if expires is not None and _grade_time(now) >= expires:
        return "expired"
    limit = grant.payload.get("use_limit")
    if type(limit) is int and uses >= limit:
        return "use_limit_reached"
    return "invalid_grant"


def ratification_grants(graph, now: datetime | None = None) -> list[dict]:
    """Owner-visible rules, including expired, exhausted and permanently revoked grants."""
    rows = []
    for grant in _nodes(graph, "Decision", RATIFICATION_GRANT_KIND):
        scope = dict(grant.payload.get("scope") or {})
        active = grant_active(graph, grant, now=now)
        uses = len(_grant_batch_consumed_action_event_ids(graph, grant))
        rows.append({"grant_id": grant.id, "action_class": scope.get("action_class"),
            "repository": scope.get("repository_identity"), "scope": scope,
            "use_limit": grant.payload.get("use_limit"), "uses": uses,
            "expires_at": grant.payload.get("expires_at"), "active": active,
            "invalidation_reason": _grant_listing_reason(graph, grant, active, uses, now),
            "revoke_route": f"/api/v1/brain/ratification-grants/{grant.id}/revoke"})
    return rows


def grant_active(graph, grant, *, now: datetime | None = None) -> bool:
    """Whether a grant can still be applied to another action right now."""
    if not _grant_consent_valid(graph, grant):
        return False
    records = _grant_batch_consumption_records(graph, grant)
    if len({action for _, action in records}) != len(records) or any(
            _grant_use_record(graph, grant, answer, action) is None for answer, action in records):
        return False
    if _grant_invalidation_recorded(graph, grant):
        return False
    reason = _grant_invalid_reason(graph, grant)
    if reason is not None:
        _ensure_grant_invalidated(graph, grant, reason)
        return False
    current = _grade_time(now)
    expires_at = _parse_time(grant.payload.get("expires_at"))
    # Exclusive deadline: a use recorded at (or after) the exact expiry
    # instant is already too late, never a boundary that still counts.
    granted_at = _parse_time(grant.payload.get("granted_at"))
    if granted_at is None or expires_at is None or not granted_at <= current < expires_at:
        return False
    use_limit = grant.payload.get("use_limit")
    if type(use_limit) is not int or use_limit <= 0:
        return False
    return len(_grant_batch_consumed_action_event_ids(graph, grant)) < use_limit


def _apply_ratification_grant_locked(graph, transaction, grant, *, now=None) -> list[str]:
    """Ratify as many matching pending cards as remaining capacity allows,
    oldest first. Must run inside an already-open graph transaction, whose
    exclusive write reservation is what makes concurrent or repeated calls
    serialize instead of double-counting or exceeding the limit."""
    if not grant_active(graph, grant, now=now):
        return []
    origin = grant.payload.get("origin_action_event_id")
    batch_consumed = _grant_batch_consumed_action_event_ids(graph, grant)
    exclude = {*batch_consumed, origin} if isinstance(origin, str) else set(batch_consumed)
    remaining = grant.payload["use_limit"] - len(batch_consumed)
    if remaining <= 0:
        return []
    created: list[str] = []
    for candidate in _pending_grant_candidates(graph, grant, consumed=exclude):
        if remaining <= 0:
            break
        action_event_id = candidate.payload.get("action_event_id")
        if action_event_id in exclude:
            # A duplicate card for an action this same batch already
            # consumed a moment ago: recheck membership before answering
            # another candidate, never trust the snapshot taken before
            # this loop started.
            continue
        if _answers(graph, candidate):
            # Answered by someone else (an owner Reverse, most likely)
            # since the candidate list was built; leave it alone.
            continue
        current = _grade_time(now)
        if not _parse_time(grant.payload["granted_at"]) <= current < _parse_time(grant.payload["expires_at"]):
            break
        answer = transaction.put_node("Answer", {
            "choice": "ratify", "approver": RATIFICATION_GRANT_ACTOR,
            "kind": RATIFICATION_GRANT_CONSUMPTION_KIND,
            "grant_id": grant.id,
            "action_event_id": action_event_id, "consumed_at": _grade_timestamp(current),
        }, {"creator": RATIFICATION_GRANT_ACTOR})
        recorded_at = _parse_time(answer.created_at)
        if recorded_at is None or not _parse_time(grant.payload["granted_at"]) <= recorded_at < _parse_time(grant.payload["expires_at"]):
            raise _GrantUseExpired("brain.ratification.grant_expired_during_recording")
        transaction.put_edge(answer.id, candidate.id, "answers")
        transaction.put_edge(answer.id, grant.id, "derived_from")
        action_event = graph.require(action_event_id)
        receipt = transaction.put_node("Receipt", grant_use_payload(grant, candidate, action_event, answer),
                                       {"creator": RATIFICATION_GRANT_ACTOR})
        if not _parse_time(grant.payload["granted_at"]) <= _parse_time(receipt.created_at) < _parse_time(grant.payload["expires_at"]):
            raise _GrantUseExpired("brain.ratification.grant_expired_during_recording")
        transaction.put_edge(answer.id, receipt.id, "produced")
        created.append(answer.id)
        exclude.add(action_event_id)
        remaining -= 1
    return created


def grant_use_payload(grant, decision, action, answer):
    """The version-one receipt binding shared by recording and replay."""
    return {"effect": RATIFICATION_GRANT_CONSUMPTION_KIND,
        "grant_id": grant.id, "grant_digest": grant.digest, "answer_id": answer.id,
        "decision_id": decision.id, "decision_digest": decision.digest,
        "action_event_id": action.id, "action_digest": action.digest,
        "offer_digest": grant.payload.get("offer_digest")}


def _grant_use_record(graph, grant, answer, action_id):
    """A self-declared grant_id is insufficient: require the atomic use receipt."""
    decisions = [node for _, node in graph.neighbors(answer.id, edge_type="answers", direction="out")]
    receipts = [node for _, node in graph.neighbors(answer.id, edge_type="produced", direction="out")]
    sources = [node.id for _, node in graph.neighbors(answer.id, edge_type="derived_from", direction="out")]
    if len(decisions) != 1 or len(receipts) != 1 or sources != [grant.id]:
        return None
    decision, receipt = decisions[0], receipts[0]
    action = graph.get(str(action_id or ""))
    recorded = _parse_time(receipt.created_at)
    starts, ends = _parse_time(grant.payload.get("granted_at")), _parse_time(grant.payload.get("expires_at"))
    if recorded is None or starts is None or ends is None or not starts <= recorded < ends:
        return None
    if (action is None or action_id == grant.payload.get("origin_action_event_id")
            or decision.payload.get("action_event_id") != action_id
            or answer.payload.get("choice") != "ratify" or answer.payload.get("grant_id") != grant.id
            or answer.payload.get("kind") != RATIFICATION_GRANT_CONSUMPTION_KIND
            or answer.payload.get("approver") != RATIFICATION_GRANT_ACTOR
            or answer.provenance.get("creator") != RATIFICATION_GRANT_ACTOR
            or answer.payload.get("action_event_id") != action_id
            or receipt.type != "Receipt" or receipt.provenance.get("creator") != RATIFICATION_GRANT_ACTOR
            or not _published_in_order(graph, grant.id, answer.id, receipt.id)
            or not _published_in_order(graph, decision.id, answer.id)
            or receipt.payload != grant_use_payload(grant, decision, action, answer)):
        return None
    return receipt if _grant_links_precede_receipt(graph, grant, answer, decision, action, receipt) else None


def _grant_links_precede_receipt(graph, grant, answer, decision, action, receipt):
    origin = graph.get(str(grant.payload.get("origin_decision_id") or ""))
    consent = graph.get(str(grant.payload.get("origin_answer_id") or ""))
    if origin is None or consent is None:
        return False
    derived = [node for node in _grant_answers(graph, grant)
               if _published_in_order(graph, node.id, receipt.id)]
    if len(derived) != 1:
        return False
    original_action = graph.get(str(origin.payload.get("action_event_id") or ""))
    if original_action is None:
        return False
    edges = []
    for node, relations in ((answer, ("answers", "derived_from")), (decision, ("decides",)),
                            (origin, ("decides",)), (consent, ("answers",)),
                            (grant, ("derived_from",)), (derived[0], ("answers", "derived_from"))):
        for relation in relations:
            edges.extend(edge for edge, _ in graph.neighbors(node.id, edge_type=relation, direction="out"))
    for completed in (action, original_action):
        evidence = graph.get(str(completed.payload.get("ratification_evidence_id") or ""))
        if evidence is None:
            return False
        edges.extend(edge for edge, _ in graph.neighbors(evidence.id, edge_type="derived_from", direction="out"))
    # The produced edge is a navigation link written after the receipt. The
    # authority edges above must already exist when the immutable receipt does.
    return links_precede_node(graph, edges, receipt)


def apply_ratification_grant(graph, grant, *, now: datetime | None = None) -> list[str]:
    """Standalone entry point: opens its own transaction, so repeated or
    concurrent calls serialize and cannot double-count or exceed the limit."""
    try:
        with graph.transaction() as transaction:
            return _apply_ratification_grant_locked(graph, transaction, grant, now=now)
    except _GrantUseExpired:
        return []


def reconcile_ratification_grants(
    graph, *, now: datetime | None = None,
) -> list[str]:
    """Apply every still-active grant to whatever pending cards now match
    it. Safe to call repeatedly (each grant's own transaction re-reads its
    consumed set and remaining capacity fresh)."""
    created: list[str] = []
    for grant in _active_ratification_grants(graph):
        created.extend(apply_ratification_grant(graph, grant, now=now))
    return created
