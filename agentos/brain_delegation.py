"""Graph-native, Goal-scoped delegation for Operator Brain approvals."""

from __future__ import annotations
from .storage.node_reads import iter_select

from collections.abc import Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
import fnmatch
import hashlib
import json
from pathlib import Path
import os
import re
import threading
import time
import traceback

from . import approval_binding, brain_trust, policy as policy_mod, repo_identity, spec_gate, static_facts
from . import workflow_profiles as workflow_profiles_mod
from .approval_persistence import commit as commit_approval
from .workflow import WorkflowCommand
from .storage.node_reads import select as select_nodes
from .goal_contract import current_use_findings, parse_goal_contract
from .intent_trace import resolve_conversation_idea, resolve_origin_idea
from .mission import (
    check_approval, default_authority_envelope, mission_digest)
from .test_impact import _gate_manifest_registry
from .verification_preflight import (
    blocking_findings, format_findings, preflight_verification,
)


KIND = "operator_brain.goal_delegation"
DEFERRAL_KIND = "operator_brain.deferred_proposal"
#: Written by the Brain only when a Mission action claim provably produced
#: no effect; the claim then no longer fences that Mission version.
EFFECT_CLAIM_RELEASED = "operator_brain.effect_claim_released"
DEFERRAL_REPLAY_KIND = "operator_brain.deferral_replay"
DEFERRAL_REPORT = (
    "Waiting for the goal's Delegate card; once authorized this action needs no card.")
# Contract 2 (2026-09-03): one owner-authorized Decision covers, for the
# exact Ideas and Missions named in the Goal, mission approval, planning,
# and budgeted retry. Contract-1 Decisions (approval only) are inert: every
# ``require_*`` demands the current version, so a fresh ``/delegate-approvals``
# under the goal is the only way to re-open the grant.
CONTRACT_VERSION = 2
ACTION_CLASS = brain_trust.CLASS_MISSION_APPROVAL
NAMED_ACTION_CLASSES = (
    brain_trust.CLASS_MISSION_APPROVAL, brain_trust.CLASS_PLAN_QUEUED,
    brain_trust.CLASS_RETRY, brain_trust.CLASS_PLANNING_ANSWER,
    brain_trust.CLASS_DERIVED_IDEA,
    brain_trust.CLASS_PLANNING_RETRY,
    brain_trust.CLASS_CORRECTIVE_REPLY,
)
ACTION_CLASSES = (*NAMED_ACTION_CLASSES, brain_trust.CLASS_SUBMIT_IDEA)
# Owner direction 2026-11-05 ("by default we want to have fewer required
# decisions not more"): an Autopilot card asked for in the autonomous decision
# mode also covers the goal's landing and delivery retries, and corrective
# replies for its failed and gate-blocked Builds. The card records the mode
# the owner consented to; a setting may narrow what an answered card allows
# but never widen it.
DECISION_MODE_KEY = "brain.decision_mode"
ALWAYS_ASK_KEY = "brain.always_ask"
AUTONOMOUS, SUPERVISED, MANUAL = "autonomous", "supervised", "manual"
AUTONOMOUS_ACTION_CLASSES = (brain_trust.CLASS_DEPLOY_ADJACENT,)
# Owner ruling 2026-11-05: an Autopilot (repository) grant also covers
# cancelling the goal's Builds that another Build of the same Work replaced.
REPOSITORY_ACTION_CLASSES = (*NAMED_ACTION_CLASSES, brain_trust.CLASS_CANCEL_SUPERSEDE,
                             *AUTONOMOUS_ACTION_CLASSES)
AUDITED_ACTION_CLASSES = (*ACTION_CLASSES, brain_trust.CLASS_CANCEL_SUPERSEDE,
                          *AUTONOMOUS_ACTION_CLASSES)
#: The owner's names for brain.always_ask: each keeps its classes asking.
ASK_CATEGORIES = {
    "approvals": (brain_trust.CLASS_MISSION_APPROVAL,),
    "planning": (brain_trust.CLASS_PLAN_QUEUED, brain_trust.CLASS_PLANNING_ANSWER,
                 brain_trust.CLASS_PLANNING_RETRY, brain_trust.CLASS_DERIVED_IDEA,
                 brain_trust.CLASS_SUBMIT_IDEA, "planning_amendment"),
    "retries": (brain_trust.CLASS_RETRY,),
    "corrections": (brain_trust.CLASS_CORRECTIVE_REPLY,),
    "cancels": (brain_trust.CLASS_CANCEL_SUPERSEDE,),
    "landing": (brain_trust.CLASS_DEPLOY_ADJACENT,),
}
PLANNING_ANSWER_LIMIT = 2000
PLANNING_ANSWER_ROUNDS = 3
# An answer steers the planner; it may not name Agent OS's own surfaces or
# rewrite the mission envelope. Target-repository paths stay allowed.
_ANSWER_FORBIDDEN = re.compile(
    r"(?:^|[\s(\[`'\"])(?:agentos|tools|\.claude)/|writable_paths",
    re.IGNORECASE)
RETRY_ACTIONS = frozenset({"retry_run", "retry_pipeline"})
SCOPE_EXACT = "exact"
SCOPE_REPOSITORY = "repository_owner_queued"
# Owner ruling 2026-10-13: a repository grant may also adopt Ideas that agents
# queued on the owner's behalf. The card names that explicitly; the policy key
# brain.autopilot_adopts_machine_queued selects it for new grants only.
SCOPE_REPOSITORY_ALL = "repository_all_queued"
SCOPE_GOAL_BOUND = "goal_bound"
SCOPE_KINDS = (SCOPE_EXACT, SCOPE_REPOSITORY, SCOPE_REPOSITORY_ALL, SCOPE_GOAL_BOUND)
REPOSITORY_SCOPES = (SCOPE_REPOSITORY, SCOPE_REPOSITORY_ALL)
WITHDRAWN = "withdrawn"


def protected_paths_granted(grant_payload) -> bool:
    """Whether an answered repository grant covers Agent OS's own protected
    files. Only a card that recorded the owner's consent does (2026-11-04)."""
    return (isinstance(grant_payload, Mapping) and grant_payload.get("protected_paths") is True
            and grant_payload.get("scope_kind") in REPOSITORY_SCOPES)


def autonomous_grant(grant_payload) -> bool:
    """Whether an answered repository grant recorded the owner's consent to
    the autonomous decision mode (2026-11-05)."""
    return (isinstance(grant_payload, Mapping) and grant_payload.get("decision_mode") == AUTONOMOUS
            and grant_payload.get("scope_kind") in REPOSITORY_SCOPES)


def decision_mode() -> str:
    """The owner's live decision mode; a setting that cannot be read asks."""
    from . import policy
    try:
        return policy.get_enum(DECISION_MODE_KEY)
    except Exception:
        return MANUAL


def always_asks(action_class) -> bool:
    """Whether the owner's live settings keep this class asking: the manual
    mode, or a category named in brain.always_ask. Settings only narrow."""
    from . import policy
    try:
        categories = policy.get_globs(ALWAYS_ASK_KEY)
    except Exception:
        return True
    return decision_mode() == MANUAL or any(
        action_class in ASK_CATEGORIES.get(name, ()) for name in categories)


def brain_follows_up() -> bool:
    """Whether the Operator Brain is on in the autonomous decision mode: it
    then owns the follow-up a notice card used to hand the owner."""
    from . import policy
    try:
        return policy.get_bool("brain.enabled") and decision_mode() == AUTONOMOUS
    except Exception:
        return False


def autonomous_coverage(graph, mission) -> bool:
    """Whether an answered autonomous Autopilot card covers this Build, so the
    Operator Brain owns its follow-up. Builds of other repositories and goals
    keep their notices."""
    from .brain import BRAIN_EPOCH
    if mission is None or not brain_follows_up():
        return False
    actor = brain_trust.OPERATOR_ACTOR
    for decision in _grant_decisions(graph, actor=actor):
        answer = _owner_answer(graph, decision, actor=actor)
        if answer is not None and autonomous_grant(decision.payload) and _mission_covered(
                graph, decision.payload, mission, goal_id=str(decision.payload.get("goal_id") or ""),
                actor=actor, brain_epoch=BRAIN_EPOCH, owner=_answer_owner(answer)):
            return True
    return False


def _require_autonomous(decision, *, before_id=None):
    """The owner recorded autonomous consent on this card, and the live mode
    still allows it. A replay judges only the recorded card."""
    if not autonomous_grant(decision.payload):
        raise DelegationError("brain.delegation.contract_invalid")
    if before_id is None and decision_mode() != AUTONOMOUS:
        raise DelegationError("brain.delegation.mode_narrowed", decision_mode())


def _require_live_settings(action_class):
    """The owner's live settings still allow this class without a card: the
    manual mode and a brain.always_ask category each refuse the next effect
    under a card answered earlier. A setting that cannot be read refuses."""
    from . import policy
    mode = decision_mode()
    if mode == MANUAL:
        raise DelegationError("brain.delegation.mode_narrowed", mode)
    try:
        categories = policy.get_globs(ALWAYS_ASK_KEY)
    except Exception:
        raise DelegationError("brain.delegation.always_ask") from None
    for name in categories:
        if action_class in ASK_CATEGORIES.get(name, ()):
            raise DelegationError("brain.delegation.always_ask", name)
GOAL_TARGET_KIND = "operator_brain.goal_target_added"
_GRAPH_ID_RE = re.compile(r"(?<![0-9A-Z])[0-9A-HJKMNP-TV-Z]{26}(?![0-9A-Z])",
                          re.IGNORECASE)
RETRY_STATES = frozenset({"FAILED", "RECOVERY_REQUIRED"})
RECOVERY_DIAGNOSIS_KIND = "operator_brain.recovery_diagnosis"
AUTHORIZATION_MODE = "goal_delegated"
AUTO_APPROVAL_POLICY_KEY = "autonomy.low_risk_spec_auto_approval"
#: ``python3 -m agentos.<module> --help`` import smoke checks auto-approval accepts.
_AGENTOS_MODULE = re.compile(r"agentos(\.[a-z_][a-z0-9_]*)+")
AUTO_APPROVAL_ACTOR = "agentos-policy"
AUTO_APPROVAL_CHECK_NAMES = (
    "guarded-path", "preflight", "hermetic-verification",
    "base-freshness", "risk-tier", "authority-exception",
)
_INTERNAL_ACTORS = frozenset({
    "agentos", "operator-brain", "brain-assistant", "oracle",
    brain_trust.AUTO_RATIFY_ACTOR,
})

_CARD_TEXT = {
    SCOPE_REPOSITORY: (
            "Autopilot this repository?",
            "Allow Operator Brain, for this active Goal only, to plan every "
            "Idea you queue in this repository, answer the planner's "
            "clarifying questions on your behalf with the smallest safe "
            "reading of your idea, approve ready Missions produced from "
            "them in the guarded lane, and make budgeted "
            "retry_run/retry_pipeline attempts backed by a recorded "
            "recovery diagnosis? The grant excludes enforcement paths, "
            "overrides, delivery/land, other cancels, other repositories, "
            "and Ideas queued by anyone but you.",
            "Autopilot"),
    SCOPE_REPOSITORY_ALL: (
            "Autopilot every queued Idea in this repository?",
            "Allow Operator Brain, for this active Goal only, to plan every "
            "Idea queued in this repository, INCLUDING Ideas queued by agents, "
            "coordinators and earlier Brain runs on your behalf, answer the "
            "planner's clarifying questions with the smallest safe reading of "
            "each idea, approve ready Missions produced from them in the "
            "guarded lane, and make budgeted retry_run/retry_pipeline attempts "
            "backed by a recorded recovery diagnosis? The grant excludes "
            "enforcement paths, overrides, delivery/land, other cancels, and "
            "other repositories.",
            "Autopilot all queued"),
    SCOPE_EXACT: (
            "Delegate this Goal to Operator Brain?",
            "Allow Operator Brain, for this active Goal only, to plan the "
            "exact Ideas it names, answer the planner's clarifying questions "
            "about them on your behalf, approve ready Missions produced from "
            "them, and make budgeted retry_run/retry_pipeline attempts "
            "backed by a recorded recovery diagnosis on those Missions (and "
            "on any Mission the Goal names)? The grant excludes enforcement "
            "paths, overrides, delivery/land, cancel, and other work.",
            "Delegate"),
    SCOPE_GOAL_BOUND: (
        "Delegate this Goal to Operator Brain?",
        "Allow Operator Brain, for this active Goal only, to submit the Ideas "
        "it writes for this Goal in this repository, plan them, answer the "
        "planner's clarifying questions on your behalf, approve the ready "
        "Missions produced from them, and make budgeted retry_run/retry_pipeline "
        "attempts backed by a recorded recovery diagnosis? The grant covers "
        "only work the Brain binds to this Goal and excludes enforcement paths, "
        "overrides, delivery/land, cancel, other repositories, and other work.",
        "Delegate"),
}


def scope_action_classes(scope_kind):
    if scope_kind in REPOSITORY_SCOPES:
        return REPOSITORY_ACTION_CLASSES
    return ACTION_CLASSES if scope_kind == SCOPE_GOAL_BOUND else NAMED_ACTION_CLASSES



class DelegationError(RuntimeError):
    """Stable refusal at the delegated-approval boundary."""

    def __init__(self, code: str, detail: object = None) -> None:
        self.code, self.detail = code, detail
        super().__init__(code + (f": {detail}" if detail is not None else ""))


@dataclass(frozen=True)
class _GrantHead:
    """The facts every grant binding shares: which Decision, which owner
    Answer, which Goal revision, which repository."""

    decision_id: str
    answer_id: str
    delegated_by: str
    goal_id: str
    goal_digest: str
    repository_identity: str

    def as_dict(self) -> dict[str, object]:
        return dict(self.__dict__)


@dataclass(frozen=True)
class DelegationBinding(_GrantHead):
    idea_id: str
    mission_id: str
    mission_version: str
    world_digest: str
    mission_digest: str
    base_commit: str
    action_class: str = brain_trust.CLASS_MISSION_APPROVAL


@dataclass(frozen=True)
class PlanGrantBinding(_GrantHead):
    """Exact facts one delegated ``plan_queued`` effect is bound to."""

    idea_id: str
    idea_digest: str
    engine: str
    action_class: str = brain_trust.CLASS_PLAN_QUEUED


@dataclass(frozen=True)
class SubmitIdeaGrantBinding(_GrantHead):
    text_digest: str
    engine: str
    action_class: str = brain_trust.CLASS_SUBMIT_IDEA


@dataclass(frozen=True)
class DerivedIdeaGrantBinding(_GrantHead):
    evidence_id: str
    evidence_digest: str
    evidence_kind: str
    text_digest: str
    budget_limit: int
    derived_consumed: int
    action_class: str = brain_trust.CLASS_DERIVED_IDEA


@dataclass(frozen=True)
class RetryGrantBinding(_GrantHead):
    """Exact facts one delegated budgeted retry effect is bound to."""

    action: str
    mission_id: str
    mission_version: str
    world_digest: str
    mission_state: str
    diagnosis_id: str
    diagnosis_digest: str
    budget_limit: int
    attempts_consumed: int
    action_class: str = brain_trust.CLASS_RETRY


def _service_error(code: str, detail: object = None):
    # Imported only when a service command runs. MissionService imports this
    # module to acquire the mixin, so a module-level import would be circular.
    from .service import ServiceError
    return ServiceError(code, detail)


def reply_claim_consumed(claim, action, conversation) -> bool:
    """A reply claim fences replays of one reply: the Brain's reply to the
    planning conversation head it answered. Once that reply reached the
    conversation (a Brain turn recorded after the claim, on a newer head),
    the planner has spoken again and the next reply is a distinct effect.
    Someone else advancing the head (an owner amendment) consumes nothing.
    Found live 2026-10-27: the Brain answered a planner, the planner came
    back with a question at the same mission version, and every further
    reply came back "duplicate" against the first reply's claim. A cancel
    after that answer is distinct too: a corrective reply on a ready Build
    leaves its version unchanged, so its claim fenced the cancel of the Build
    the reply replaced (2026-11-06, 01M6PFGW33 and 01M6N3P7DF)."""
    recorded = claim.payload.get('conversation_head')
    if (action not in ('reply', 'cancel') or claim.payload.get('action') != 'reply'
            or conversation is None or not isinstance(recorded, str)
            or recorded == conversation.id):
        return False
    since = str(claim.created_at or '')
    return any(turn.get('role') == brain_trust.OPERATOR_ACTOR
               and str(turn.get('at') or '') >= since
               for turn in conversation.payload.get('turns') or []
               if isinstance(turn, dict))


#: Effects that are the Build's own reducer transition, one service call each.
SERVICE_CALL_ACTIONS = frozenset({"retry_run", "retry_delivery", "retry_pipeline", "cancel"})


def refused_without_effect(graph, claim) -> bool:
    """A retry or cancel that failed at the claimed Build version had no effect.

    A claim is found only at the Build's current version, so no reducer
    transition happened since it was made, and for these actions the
    transition is the effect. A failure recorded for the claim must not fence
    the next proposal at this version: on 2026-11-04 and 2026-11-05 refused
    cancels and retries fenced six Builds for up to 20 hours.
    """
    payload = claim.payload
    if payload.get("action") not in SERVICE_CALL_ACTIONS:
        return False
    since = str(claim.created_at or "")
    return any(str(node.created_at or "") >= since for node in iter_select(graph, "Event", payload={
        "kind": "operator_brain.action", "action": payload.get("action"), "status": "failure",
        "mission_id": payload.get("mission_id"), "mission_version": payload.get("mission_version"),
    }, provenance={"creator": claim.provenance.get("creator")}))


def settled_land_allows(service, tx, claim, action, delegation):
    """A settled landing refusal cannot consume a distinct scoped correction:
    a maintenance reply, or a goal-authorized corrective reply (2026-11-06:
    after an autonomous land came back no-effect, the land claim fenced the
    corrective reply that is the only way forward)."""
    from .brain_maintenance import is_binding
    corrective = (isinstance(delegation, Mapping)
                  and delegation.get('action_class') == brain_trust.CLASS_CORRECTIVE_REPLY)
    if action == 'reply' and not (is_binding(delegation) or corrective):
        return False
    return bool(settled_land_evidence(service.graph, tx, claim, action,
                                     conversation_id=delegation.get('conversation_id') if action == 'reply' else None))


def settled_land_evidence(graph, tx, claim, action, *, conversation_id=None):
    """Claim disposition only; callers retain their own action authorization."""
    from .storage.delivery_request import land_claim_evidence
    from .storage.landing_jobs import claim_release_evidence
    if claim.payload.get('action') != 'land' or action not in {'land', 'reply'}:
        return None
    from .intent_trace import resolve_planning_conversation
    if action == 'reply':
        mission = graph.require(str(claim.payload.get('mission_id') or ''))
        current = resolve_planning_conversation(graph, mission)
        if current is None or current.id != conversation_id:
            return None
    return (claim_release_evidence(graph, tx, claim, correction=action == 'reply')
            or land_claim_evidence(graph, tx, claim, correction=action == 'reply'))


class ServiceMixin:
    """Approval and effect-claim commands, including delegated validation."""

    @staticmethod
    def _approval_path_is_guarded(path: str, patterns: Sequence[str]) -> bool:
        for pattern in patterns:
            if fnmatch.fnmatch(path, pattern):
                return True
            prefix = pattern[:-1] if pattern.endswith("*") else pattern
            if prefix.endswith("/") and path.startswith(prefix):
                return True
        return False

    @staticmethod
    def _automatic_verification_observation(
        payload: Mapping[str, object], *, repo_root: str, base_commit: str,
    ) -> dict:
        commands = [list(command or []) for command in
                    payload.get("verification_commands") or []]
        observation = {"commands": commands, "modules": [], "problems": []}
        try:
            manifest = _gate_manifest_registry(Path(repo_root), base_commit)
            if manifest is None:
                raise ValueError("tests/gate_manifest.json is unavailable")
            registered, hermetic = manifest
        except Exception as exc:
            observation["problems"].append({
                "code": "gate_manifest_unobservable",
                "detail": str(exc)[:400],
            })
            registered = hermetic = frozenset()

        # A registered module outside the hermetic allowlist still qualifies
        # when the containment-hazard inventory does not name it: preflight
        # already refuses those hazards in every spec (owner ruling
        # 2026-11-21, after nearly every planned spec fell back to a person).
        try:
            from .verification_preflight import hazardous_test_modules
            hazardous = hazardous_test_modules(repo_root) if repo_root else None
        except Exception as exc:
            observation["problems"].append({
                "code": "hazard_inventory_unobservable",
                "detail": str(exc)[:400],
            })
            hazardous = None

        diff_checks = 0
        modules: list[str] = []
        module_results: list[dict] = []
        for index, command in enumerate(commands):
            tokens = [str(token) for token in command]
            if (len(tokens) == 3 and Path(tokens[0]).name == "git"
                    and tokens[1:] == ["diff", "--check"]):
                diff_checks += 1
                continue
            if (len(tokens) == 4 and Path(tokens[0]).name in ("python", "python3")
                    and tokens[1] == "-m" and tokens[3] == "--help"
                    and _AGENTOS_MODULE.fullmatch(tokens[2])):
                # An import smoke check of an agentos module; it writes nothing.
                continue
            try:
                module_flag = tokens.index("-m")
            except ValueError:
                module_flag = -1
            if (module_flag < 0 or module_flag + 1 >= len(tokens)
                    or tokens[module_flag + 1] != "unittest"
                    or Path(tokens[0]).name not in ("python", "python3")):
                observation["problems"].append({
                    "code": "verification_command_not_registered_unittest",
                    "command_index": index,
                })
                continue
            arguments = tokens[module_flag + 2:]
            declared = [token for token in arguments
                        if token.startswith("tests.test_")
                        or token.startswith("tests/test_")]
            if not declared:
                observation["problems"].append({
                    "code": "verification_module_missing",
                    "command_index": index,
                })
                continue
            unexpected = [token for token in arguments
                          if not token.startswith("-") and token not in declared]
            if unexpected:
                observation["problems"].append({
                    "code": "verification_argument_ambiguous",
                    "command_index": index, "arguments": unexpected,
                })
            for declared_module in declared:
                normalized = declared_module.replace("/", ".")
                if normalized.endswith(".py"):
                    normalized = normalized[:-3]
                module = normalized.split(".", 2)[1]
                modules.append(module)
                module_results.append({
                    "module": module,
                    "registered": module in registered,
                    "hermetic": module in hermetic,
                    "hazardous": None if hazardous is None else module in hazardous,
                })
                if module not in registered:
                    observation["problems"].append({
                        "code": "verification_module_unregistered",
                        "module": module,
                    })
                elif module not in hermetic and (hazardous is None or module in hazardous):
                    observation["problems"].append({
                        "code": "verification_module_not_hermetic",
                        "module": module,
                    })
        if diff_checks != 1:
            observation["problems"].append({
                "code": "git_diff_check_count", "observed": diff_checks,
                "required": 1,
            })
        if not modules:
            observation["problems"].append({
                "code": "registered_verification_missing",
            })
        observation["modules"] = modules
        observation["module_results"] = module_results
        observation["git_diff_check_count"] = diff_checks
        return observation

    def approval_observations(self, payload: Mapping[str, object], *,
                              base_freshness: Mapping[str, object] | None = None,
                              inputs: Mapping[str, Mapping[str, str]] | None = None) -> dict:
        """The policy gate's payload-only observations, bound to the mission digest.

        These run git and the verification preflight, so a caller that will
        hold the workspace write lock computes them first and passes them to
        ``automatic_approval_evaluation``. ``base_freshness`` reuses a check
        the readiness gate already made on the same payload. ``inputs`` are
        the repository inputs' identities, captured before any check ran;
        without them they are captured here first. Everything that depends
        on authority or on the Decision stays in the evaluation.
        """
        from .mission_contract import mission_contract
        payload = dict(payload)
        contract = mission_contract(payload)
        repo_root = contract.repository.root
        base_commit = contract.repository.base_commit
        if inputs is None:
            inputs = input_identities(repo_root, approval_input_paths(payload)) if repo_root else {}
        try:
            findings = preflight_verification(
                [list(argv) for argv in contract.verification_commands],
                writable_paths=list(contract.writable_paths),
                repo_root=repo_root or None, payload=payload)
            # Warnings are advisory: a pinned-surface warning on the registry
            # docs nearly every planned spec writes kept them all from
            # automatic approval (owner ruling 2026-11-22). The merge gate
            # still runs the pinned suites. Any other severity blocks.
            blocking = [finding for finding in findings
                        if not (isinstance(finding, Mapping)
                                and finding.get("severity") == "warning")]
            preflight_observation = {
                "passed": not blocking, "observed": {"findings": findings}}
        except Exception as exc:
            preflight_observation = {
                "passed": False, "observed": {"error": str(exc)[:400]}}
        verification = self._automatic_verification_observation(
            payload, repo_root=repo_root, base_commit=base_commit)
        hermetic_observation = {
            "passed": not verification["problems"],
            "observed": verification,
        }
        try:
            freshness = (dict(base_freshness) if base_freshness is not None
                         else spec_gate._base_freshness(payload, repo_root, None))
            # A base behind origin/main only on paths the spec does not
            # write is as safe to approve as a current one.
            status = freshness.get("status")
            evidence = freshness.get("evidence")
            disjoint = (status == "stale-but-disjoint"
                        and isinstance(evidence, Mapping)
                        and evidence.get("overlap") == [])
            base_observation = {
                "passed": status == "current" or disjoint,
                "observed": freshness,
            }
        except Exception as exc:
            base_observation = {
                "passed": False, "observed": {"error": str(exc)[:400]}}
        return {"mission_digest": mission_digest(payload),
                "preflight": preflight_observation,
                "hermetic-verification": hermetic_observation,
                "base-freshness": base_observation, "inputs": dict(inputs)}

    def automatic_approval_evaluation(self, mission, decision, *,
                                      observations: Mapping[str, object] | None = None) -> dict:
        """Evaluate the complete fail-closed policy gate without mutation.

        ``observations`` are the payload-only observations from
        ``approval_observations``, or the ones a ``prepared_approval_observations``
        block made on this thread. They are used only when they are bound to
        this mission's digest; otherwise they are computed now.
        """
        try:
            policy = policy_mod.observe_bool(AUTO_APPROVAL_POLICY_KEY)
        except Exception as exc:
            policy = {"observable": False, "value": False,
                      "error": str(exc)[:400]}
        payload = dict(mission.payload)
        repository = payload.get("repository") or {}
        repo_root = str(repository.get("root") or "")
        base_commit = str(repository.get("base_commit") or "")
        prepared = _prepared_observations(payload, observations)
        if prepared is None:
            prepared = self.approval_observations(payload)
        changed = changed_inputs(prepared)
        if changed:
            # A repository input the checks read changed since they ran. The
            # mission stays SPEC_READY for the owner; nothing is recomputed
            # here, because this may run under the workspace write lock.
            prepared = {**prepared, "preflight": {
                "passed": False,
                "observed": {"status": "inputs-changed", "changed": changed[:20]}}}

        try:
            patterns = policy_mod.get_globs("workflow.guarded_paths")
            guarded = sorted(path for path in
                             (str(item) for item in
                              payload.get("writable_paths") or [])
                             if self._approval_path_is_guarded(path, patterns))
            guarded_observation = {
                "passed": not guarded,
                "observed": {"guarded_paths": guarded,
                             "writable_paths": list(
                                 payload.get("writable_paths") or [])},
            }
        except Exception as exc:
            guarded_observation = {
                "passed": False, "observed": {"error": str(exc)[:400]}}

        preflight_observation = prepared["preflight"]
        hermetic_observation = prepared["hermetic-verification"]
        base_observation = prepared["base-freshness"]

        routing = payload.get("routing") or {}
        evidence_pack = decision.payload.get("evidence_pack") or {}
        mission_risk = routing.get("risk_tier")
        decision_risk = evidence_pack.get("risk_tier")
        risk_observation = {
            "passed": mission_risk == decision_risk == "low",
            "observed": {"mission": mission_risk, "decision": decision_risk},
        }
        exception_fields = [field for field in (
            "authority_exception", "authority_envelope_exception",
        ) if payload.get(field) is not None]
        # Every composed Mission now carries the canonical default envelope
        # (mission.default_authority_envelope); only a deviation from that
        # default is an authority exception.
        envelope = payload.get("authority_envelope")
        if (envelope is not None
                and envelope != default_authority_envelope(payload)):
            exception_fields.append("authority_envelope")
        exception_fields.sort()
        if payload.get("network") is True:
            exception_fields.append("network")
        authority_observation = {
            "passed": not exception_fields,
            "observed": {"exception_fields": exception_fields},
        }
        checks = [
            {"name": "guarded-path", **guarded_observation},
            {"name": "preflight", **preflight_observation},
            {"name": "hermetic-verification", **hermetic_observation},
            {"name": "base-freshness", **base_observation},
            {"name": "risk-tier", **risk_observation},
            {"name": "authority-exception", **authority_observation},
        ]
        evidence_unambiguous = (
            bool(repo_root and base_commit)
            and decision.payload.get("mission_digest") == mission_digest(payload)
            and decision.payload.get("base_commit") == base_commit
            and tuple(check["name"] for check in checks)
            == AUTO_APPROVAL_CHECK_NAMES
        )
        workflow_mode = policy_mod.workflow_mode()
        return {
            "policy": policy,
            "checks": checks,
            "eligible": (
                workflow_mode != workflow_profiles_mod.HIGH_ASSURANCE
                and policy.get("observable") is True
                and policy.get("value") is True
                and evidence_unambiguous
                and all(check["passed"] for check in checks)
            ),
            "mission_evidence_unambiguous": evidence_unambiguous,
            "workflow_mode": workflow_mode,
        }

    def _require_delegation(
        self, *, delegation: Mapping[str, object], mission,
        mission_id: str, mission_version: str, world_digest: str,
        digest: str, base_commit: str, action: str | None = None,
    ) -> dict[str, object]:
        """Re-validate a Brain-supplied grant binding against live facts.

        Dispatches on the binding's own ``action_class``: an approval
        binding rebuilds the approval facts; a retry binding rebuilds the
        mission state and consumed-attempt count live, so a stale count or a
        state that moved refuses the effect. Any other class is refused.
        """
        from .brain_maintenance import is_binding, require
        if is_binding(delegation):
            return require(self, delegation, mission_id=mission_id, action=action,
                expected={'mission_version':mission_version, 'world_digest':world_digest,
                          'mission_digest':digest, 'base_commit':base_commit})
        repository_identity = self._canonical_repository_identity(
            _repository(mission))
        action_class = (delegation.get("action_class")
                        if isinstance(delegation, Mapping) else None)
        try:
            if action_class == brain_trust.CLASS_CANCEL_SUPERSEDE:
                if action != "cancel" or delegation.get("mission_id") != mission_id:
                    raise DelegationError("brain.delegation.contract_invalid")
                return require_cancel(
                    self.graph, delegation=delegation, mission_id=mission_id,
                    repository_identity=repository_identity,
                    brain_epoch=2, actor=brain_trust.OPERATOR_ACTOR)
            if action_class == brain_trust.CLASS_DEPLOY_ADJACENT:
                if action != delegation.get("action") or delegation.get("mission_id") != mission_id:
                    raise DelegationError("brain.delegation.contract_invalid")
                return require_deploy(
                    self.graph, delegation=delegation, action=action, mission_id=mission_id,
                    repository_identity=repository_identity,
                    brain_epoch=2, actor=brain_trust.OPERATOR_ACTOR)
            if action_class == brain_trust.CLASS_CORRECTIVE_REPLY:
                if action != "reply" or delegation.get("mission_id") != mission_id:
                    raise DelegationError("brain.delegation.contract_invalid")
                return require_corrective_reply(
                    self.graph, delegation=delegation,
                    conversation_id=delegation.get("conversation_id"),
                    repository_identity=repository_identity,
                    brain_epoch=2, actor=brain_trust.OPERATOR_ACTOR)
            if action_class == brain_trust.CLASS_RETRY:
                from .brain_recovery import attempts_consumed
                bound = str(delegation.get("action") or "")
                if action is not None and action != bound:
                    # The claim admits exactly the effect the grant bound.
                    raise DelegationError(
                        "brain.delegation.contract_invalid",
                        {"claimed": action, "bound": bound})
                return require_retry(
                    self.graph, delegation=delegation, action=bound,
                    mission_id=mission_id, mission_version=mission_version,
                    world_digest=world_digest,
                    mission_state=str(self._mission_row(mission_id)["state"]),
                    diagnosis_id=str(delegation.get("diagnosis_id") or ""),
                    diagnosis_digest=str(
                        delegation.get("diagnosis_digest") or ""),
                    attempts_consumed=attempts_consumed(
                        self.graph, mission_id, action),
                    repository_identity=repository_identity,
                    brain_epoch=2, actor=brain_trust.OPERATOR_ACTOR)
            if action_class not in (None, brain_trust.CLASS_MISSION_APPROVAL):
                raise DelegationError(
                    "brain.delegation.contract_invalid", action_class)
            if action is not None and action not in {"approve", "gate_spec"}:
                raise DelegationError(
                    "brain.delegation.contract_invalid", {"claimed": action})
            return require_mission_approval(
                self.graph, delegation=delegation, mission_id=mission_id,
                mission_version=mission_version, world_digest=world_digest,
                mission_digest=digest, base_commit=base_commit,
                repository_identity=repository_identity,
                brain_epoch=2, actor=brain_trust.OPERATOR_ACTOR)
        except DelegationError as exc:
            raise _service_error(exc.code, exc.detail) from exc

    def approve(
        self, *, mission_id: str, digest: str, base_commit: str,
        approver: str = "brian", override_preflight: bool = False,
        preflight_override_reason: str | None = None,
        goal_delegation: Mapping[str, object] | None = None,
        policy_checks: Sequence[Mapping[str, object]] | None = None,
    ) -> dict:
        row = self._mission_row(mission_id)
        if row["state"] != "SPEC_READY":
            raise _service_error("approve.state_invalid", row["state"])
        if goal_delegation is not None:
            if approver != brain_trust.OPERATOR_ACTOR:
                raise _service_error("brain.delegation.operator_required")
            if override_preflight:
                raise _service_error("brain.delegation.override_forbidden")
            if goal_delegation.get("action_class") not in (
                    None, brain_trust.CLASS_MISSION_APPROVAL):
                # A planning or retry grant binding can never approve.
                raise _service_error(
                    "brain.delegation.contract_invalid",
                    goal_delegation.get("action_class"))
        mission = self.graph.require(mission_id)
        check_approval(
            dict(mission.payload), approved_digest=digest,
            approved_base_commit=base_commit)
        # The approval card is answerable only inside its window; the Answer
        # inherits that window so a later launch cannot outlive it.
        card = approval_binding.require_mission_decision(
            self.graph, mission_id, dict(mission.payload), row.get("decision_id"))
        card_binding = approval_binding.binding_of(card) or {}
        if goal_delegation is not None:
            readiness = self.show(mission_id).get("spec_readiness")
            if (not isinstance(readiness, Mapping)
                    or readiness.get("ready") is not True):
                raise _service_error("brain.delegation.spec_not_ready")
            self._require_delegation(
                delegation=goal_delegation, mission=mission,
                mission_id=mission_id,
                mission_version=self.operator_mission_version(mission_id),
                world_digest=str(goal_delegation.get("world_digest") or ""),
                digest=digest, base_commit=base_commit)
        fast_path = self._fast_path_for(dict(mission.payload))
        workflow_mode = workflow_profiles_mod.selected_mode(
            policy_mod.workflow_mode(), fast_path=fast_path)
        workflow_profile = workflow_profiles_mod.profile(workflow_mode)
        if workflow_profile.requires_protected_acceptance:
            if mission.payload.get("protected_acceptance") is None:
                raise _service_error(
                    "approve.high_assurance_protected_acceptance_required",
                    "Select a current owner-controlled protected suite before approval.")
            if override_preflight:
                raise _service_error(
                    "approve.high_assurance_override_forbidden",
                    "High assurance cannot waive a blocking approval check.")
            engine_id = str(mission.payload.get("engine") or "codex")
            adapter = self.engines.get(engine_id)
            contained = bool(
                engine_id == "codex"
                or getattr(adapter, "needs_write_sandbox", False))
            if adapter is None or not contained:
                raise _service_error(
                    "approve.high_assurance_engine_uncontained",
                    f"{engine_id} has no qualified write-containment adapter.")
            if not tuple(getattr(adapter, "egress_hosts", ())):
                raise _service_error(
                    "approve.high_assurance_egress_unavailable",
                    f"{engine_id} has no declared provider egress allow-list.")
            from .runner.sandbox import host_write_sandbox_capability
            capability = host_write_sandbox_capability()
            # Admission inspects only Seatbelt; bubblewrap is contained but
            # not a qualified High Assurance path yet.
            if (not capability.os_enforced
                    or getattr(capability, "name", "Seatbelt") != "Seatbelt"):
                raise _service_error(
                    "approve.high_assurance_placement_unavailable",
                    "High Assurance requires the qualified local macOS containment path.")
            if workflow_profile.hard_runtime_limits:
                from .runner.resources import host_supported
                if not host_supported():
                    raise _service_error(
                        "approve.high_assurance_resources_unavailable",
                        "Version 2 requires local hard runtime-limit support.")
        repo_root = str(
            (mission.payload.get("repository") or {}).get("root") or ""
        ) or None
        # An automatic approval reuses the preflight evidence prepared for
        # this exact mission digest before the write lock; the preflight
        # runs git. Every authority check above and below stays live.
        prepared = (_prepared_observations(dict(mission.payload))
                    if policy_checks is not None else None)
        recorded = (prepared or {}).get("preflight", {}).get("observed", {})
        if prepared is not None and (changed_inputs(prepared)
                                     or not isinstance(recorded.get("findings"), list)):
            # Prepared evidence that no longer holds, or that never had
            # findings, is never replaced by a preflight run here.
            raise _service_error("approve.policy_evidence_invalid")
        if prepared is not None:
            findings = [dict(finding) for finding in recorded["findings"]]
        else:
            findings = preflight_verification(
                [list(argv) for argv in
                 mission.payload.get("verification_commands") or []],
                writable_paths=list(mission.payload.get("writable_paths") or []),
                repo_root=repo_root, payload=dict(mission.payload))
        blocking = blocking_findings(findings)
        if blocking and not override_preflight:
            raise _service_error("approve.verification_preflight_failed", {
                "message": format_findings(blocking), "findings": blocking})
        reason = self._validate_preflight_override_reason(
            override_preflight, preflight_override_reason)
        if goal_delegation is not None:
            self._require_delegation(
                delegation=goal_delegation, mission=mission,
                mission_id=mission_id,
                mission_version=self.operator_mission_version(mission_id),
                world_digest=str(goal_delegation.get("world_digest") or ""),
                digest=digest, base_commit=base_commit)
        if policy_checks is not None and (
                approver != AUTO_APPROVAL_ACTOR
                or tuple(str(check.get("name") or "")
                         for check in policy_checks)
                != AUTO_APPROVAL_CHECK_NAMES
                or not all(check.get("passed") is True
                           for check in policy_checks)):
            raise _service_error("approve.policy_evidence_invalid")
        from . import __version__
        answer_payload = {
            "choice": "approve", "digest": digest, "base_commit": base_commit,
            "approver": approver, "preflight_findings": findings,
            "preflight_override": bool(override_preflight),
            "workflow_mode": workflow_mode,
            "workflow_profile": workflow_profile.binding(),
            approval_binding.BINDING_FIELD: approval_binding.issue(
                digest, expires_at=card_binding.get("expires_at")),
            **({"goal_delegation": dict(goal_delegation)}
               if goal_delegation is not None else {}),
            **({"preflight_override_reason": reason}
               if reason is not None else {}),
        }
        receipt_payload = ({"effect": "automatic_mission_approval", "policy_key": AUTO_APPROVAL_POLICY_KEY,
                            "actor": AUTO_APPROVAL_ACTOR, "mission_id": mission_id,
                            "decision_id": row["decision_id"], "checks": [dict(check) for check in policy_checks]}
                           if policy_checks is not None else None)
        _, transition = commit_approval(self.graph, WorkflowCommand(
            mission_id=mission_id, to_state="APPROVED", trigger="approve",
            expected_version=row.get("workflow_version", 0), actor=approver),
            answer_payload=answer_payload, provenance={"creator": approver, "harness_version": __version__},
            decision_id=row["decision_id"], receipt_payload=receipt_payload,
            validate=lambda: approval_binding.require_mission_decision(
                self.graph, mission_id, dict(mission.payload), card.id))
        # Only this caller's successful commit admits response recovery.
        from .storage.pipeline_choice_service import approved_response
        return approved_response(self, transition, row["decision_id"], approver)

    def claim_operator_brain_action(
        self, *, mission_id: str, mission_version: str,
        world_digest: str, action: str, actor: str,
        goal_delegation: Mapping[str, object] | None = None,
    ) -> dict:
        """Atomically admit at most one Brain effect for a mission version."""
        if (goal_delegation is not None
                and actor != brain_trust.OPERATOR_ACTOR):
            raise _service_error("brain.delegation.operator_required")
        with self.graph.transaction() as tx:
            row = self._mission_row(mission_id)
            current = self._operator_mission_version(row)
            if current != mission_version:
                return {
                    "status": "stale", "effect": False,
                    "mission_id": mission_id,
                    "observed_version": mission_version,
                    "current_version": current,
                }
            mission = self.graph.require(mission_id)
            head = None
            if action in ('reply', 'cancel'):
                from .intent_trace import resolve_planning_conversation
                head = resolve_planning_conversation(self.graph, mission)
            conversation_head = head.id if head is not None and action == 'reply' else None
            if goal_delegation is not None:
                repository = _repository(mission)
                self._require_delegation(
                    delegation=goal_delegation, mission=mission,
                    mission_id=mission_id, mission_version=mission_version,
                    world_digest=world_digest,
                    digest=mission_digest(dict(mission.payload)),
                    base_commit=str(repository.get("base_commit") or ""),
                    action=action)
            # Older Brains claimed read-only reports in the operational slot.
            # Preserve those records without letting them prevent a real
            # action; every actual or unknown effect claim still fences replay.
            # A claim the Brain later proved produced no effect is released.
            released = {str(node.payload.get('claim_id')) for node in iter_select(
                self.graph, 'Event', payload={'kind': EFFECT_CLAIM_RELEASED, 'mission_id': mission_id,
                'mission_version': mission_version}, provenance={'creator': brain_trust.OPERATOR_ACTOR})}
            from .gate_reissue import blocking_reply_request
            prior = blocking_reply_request(self.graph, mission_id) if action == 'reply' else None
            prior = prior or next((claim for claim in iter_select(self.graph, 'Event', payload={
                'kind': 'operator_brain.effect_claimed', 'mission_id': mission_id,
                'mission_version': mission_version}, newest_first=False)
                if claim.id not in released and (action == 'report_only' or (
                    claim.payload.get('action') != 'report_only'
                    and not reply_claim_consumed(claim, action, head)
                    and not refused_without_effect(self.graph, claim)
                    and not settled_land_allows(self, tx, claim, action, goal_delegation)))), None)
            if prior:
                return {
                    "status": "duplicate", "effect": False,
                    "mission_id": mission_id,
                    "mission_version": mission_version,
                    "claim_id": prior.id,
                    "inspection": {"sense": "node_detail", "args": {"node_id": prior.id}},
                }
            claim = tx.put_node("Event", {
                "kind": "operator_brain.effect_claimed",
                "repo_root": str(
                    (mission.payload.get("repository") or {}).get("root") or ""),
                "mission_id": mission_id,
                "mission_version": mission_version,
                "world_digest": world_digest,
                "action": action,
                **({"conversation_head": conversation_head}
                   if conversation_head else {}),
                **({"goal_delegation": dict(goal_delegation)}
                   if goal_delegation is not None else {}),
            }, {"creator": actor})
            tx.put_edge(claim.id, mission_id, "derived_from")
            # A refusal here rolls the claim back with this transaction.
            from .storage.effect_guard import check
            check("mission.effect_claim", {"mission_id": mission_id,
                  "mission_version": mission_version, "action": action}, claim.id)
        return {
            "status": "claimed", "effect": True,
            "mission_id": mission_id, "mission_version": mission_version,
            "claim_id": claim.id,
        }


def create_decision(
    graph, *, goal, idea_ids: Sequence[str], repo_root: str,
    repository_identity: str, brain_epoch: int, actor: str,
    mission_ids: Sequence[str] = (), scope_kind: str = SCOPE_EXACT,
    protected_paths: bool = False, decision_mode: str = SUPERVISED,
):
    with graph.transaction():
        return _create_decision(graph, goal=goal, idea_ids=idea_ids, repo_root=repo_root,
            repository_identity=repository_identity, brain_epoch=brain_epoch, actor=actor,
            mission_ids=mission_ids, scope_kind=scope_kind, protected_paths=protected_paths,
            decision_mode=decision_mode)


def _create_decision(
    graph, *, goal, idea_ids: Sequence[str], repo_root: str,
    repository_identity: str, brain_epoch: int, actor: str,
    mission_ids: Sequence[str] = (), scope_kind: str = SCOPE_EXACT,
    protected_paths: bool = False, decision_mode: str = SUPERVISED,
):
    """Create or return the one delegation Decision for a Goal."""
    exact_ideas = sorted(dict.fromkeys(str(value) for value in idea_ids))
    exact_missions = sorted(dict.fromkeys(str(value) for value in mission_ids))
    if scope_kind not in SCOPE_KINDS:
        raise DelegationError("brain.delegation.contract_invalid", scope_kind)
    if scope_kind == SCOPE_EXACT and not exact_ideas and not exact_missions:
        raise DelegationError("brain.delegation.exact_ideas_required")
    if scope_kind != SCOPE_EXACT and (exact_ideas or exact_missions):
        raise DelegationError("brain.delegation.contract_invalid", scope_kind)
    contract = parse_goal_contract(goal.payload.get("statement"))
    autonomous = decision_mode == AUTONOMOUS and scope_kind in REPOSITORY_SCOPES
    expected = {
        "kind": KIND,
        "delegation_contract_version": CONTRACT_VERSION,
        "brain_epoch": brain_epoch,
        "agent_role": "operator",
        "repo_root": repo_root,
        "repository_identity": repository_identity,
        "goal_id": goal.id,
        "standing_intent_id": goal.id,
        "goal_digest": goal.digest,
        "idea_ids": exact_ideas,
        "mission_ids": exact_missions,
        "action_classes": [value for value in scope_action_classes(scope_kind)
                           if autonomous or value not in AUTONOMOUS_ACTION_CLASSES],
        "planning_retry_limit": 2,
        "scope_kind": scope_kind,
        **({"repair_monitors": list(contract.repair_monitors)} if contract.repair_monitors else {}),
        **({"protected_paths": True} if protected_paths and scope_kind in REPOSITORY_SCOPES else {}),
        **({"decision_mode": AUTONOMOUS} if autonomous else {}),
    }
    for decision in iter_select(graph, 'Decision', payload={'kind': KIND, 'goal_id': goal.id},
                                 provenance={'creator': actor}):
        if (decision.provenance.get("creator") == actor
                and decision.payload.get("protected_paths") == expected.get("protected_paths")
                and decision.payload.get("decision_mode") == expected.get("decision_mode")
                and all(decision.payload.get(key, SCOPE_EXACT
                                             if key == "scope_kind" else None)
                        == value for key, value in expected.items())):
            choice = answer_choice(graph, decision)
            if choice == WITHDRAWN:
                continue
            refusal = card_refusal(decision) if choice is None else None
            if refusal is None:
                return decision, False
            # A card past its window can never be answered: returning it left
            # /autopilot handing the owner the same dead card (2026-11-04).
            answer = graph.put_node("Answer", {
                "choice": WITHDRAWN, "reason": refusal, "approver": "agentos",
            }, {"creator": "agentos"})
            graph.put_edge(answer.id, decision.id, "answers")
    title, question, label = _CARD_TEXT[scope_kind]
    question += (" Also allow at most two retries per settled planning job for this Goal, "
                 "preserving its stored request. Uncertain outcomes require reconciliation first.")
    question += (" Also allow one corrective reply per FAILED Build produced by this Goal "
                 "when its binding review blocked it, starting from the retained candidate "
                 "and preserving the accepted scope and limits.")
    question += (
        " Also allow evidence-bound derived Ideas and their planning within "
        f"the Goal's derivation budget of {contract.derived_idea_budget} Ideas "
        "and its declared derivation paths?")
    if brain_trust.CLASS_CANCEL_SUPERSEDE in expected["action_classes"]:
        question += (" Also allow cancelling a Build produced by this Goal once another Build "
                     "of the same Work replaced it: one that merged, or a newer one the cancel "
                     "names as its successor. A running Build is never cancelled this way.")
    if autonomous:
        question += (" Decision mode: autonomous. Also let the Brain land this Goal's reviewed "
                     "Builds and retry their delivery (the merge gate still decides every merge), "
                     "and send corrective replies for its failed or gate-blocked Builds, at most "
                     f"{SPEC_READY_CORRECTIONS} per Idea. It asks you only for what this grant "
                     "excludes.")
    if expected.get("protected_paths"):
        question += (" This grant also covers work on Agent OS's own protected files (the "
                     "enforcement floor); the guarded lane still verifies and independently "
                     "reviews that work.")
    if contract.repair_monitors:
        question += (" New derived repair work requires trusted monitor evidence for: " + ", ".join(contract.repair_monitors)
                     + ". Other evidence kinds and uncited new submissions are excluded.")
    decision = graph.put_node("Decision", {
        **expected, "title": title, "question": question,
        "options": ["authorize", "reject"],
        "option_labels": {"authorize": label, "reject": "Keep asking"},
        approval_binding.BINDING_FIELD: approval_binding.issue(
            approval_binding.action_digest(expected)),
    }, {"creator": actor})
    graph.put_edge(decision.id, goal.id, "decides")
    return decision, True


def answer_choice(graph, decision) -> str | None:
    """The newest Answer's choice on a card; None while it is unanswered."""
    answers = sorted((
        node for _, node in graph.neighbors(
            decision.id, edge_type="answers", direction="in")
        if node.type == "Answer"
    ), key=lambda node: node.id)
    return answers[-1].payload.get("choice") if answers else None


def card_refusal(decision) -> str | None:
    """Why an answer to this card would be refused now (its window passed or
    its policy moved), or None while the owner can still answer it."""
    try:
        approval_binding.require_answerable(decision)
    except approval_binding.ApprovalBindingError as exc:
        return exc.code
    return None


def decision_status(graph, decision) -> str:
    choice = answer_choice(graph, decision)
    if choice is None:
        return "awaiting_human"
    return "authorized" if choice == "authorize" else "rejected"


def pending_grant_card(
    graph, *, goal_id, action_class, repository_identity, brain_epoch, actor,
):
    """The unanswered Goal delegation Decision that covers ``action_class``."""
    for decision in _grant_decisions(
            graph, actor=actor, goal_id=goal_id,
            repository_identity=repository_identity,
            brain_epoch=brain_epoch, agent_role="operator"):
        classes = decision.payload.get("action_classes")
        if (isinstance(classes, list) and action_class in classes
                and decision_status(graph, decision) == "awaiting_human"
                and card_refusal(decision) is None):
            return decision
    return None


def _open_requirements(graph, family: set[str]) -> list[str]:
    """Open requirement ids on a family's live head; none once it retires."""
    from .idea_requirements import remaining
    heads = [node for node in (graph.get(identity) for identity in sorted(family))
             if node is not None and not any(
                 linked.type == "Idea" for _, linked in graph.neighbors(
                     node.id, edge_type="supersedes", direction="in"))]
    if len(heads) != 1 or heads[0].payload.get("status") == "retired":
        return []
    return remaining(heads[0].payload)


def _idea_family_ids(graph, idea) -> set[str]:
    if idea is None or idea.type != "Idea":
        return set()
    from .storage.read_batch import prefetch
    found, frontier = set(), [idea]
    while frontier:
        # Inside a read walk, each frontier's supersedes reads are one statement.
        prefetch(graph, neighbors=[(node.id, "supersedes", direction) for node in frontier
                                   if node.id not in found for direction in ("in", "out")])
        current = frontier.pop()
        if current.id in found:
            continue
        found.add(current.id)
        for direction in ("in", "out"):
            frontier.extend(
                linked for _, linked in graph.neighbors(
                    current.id, edge_type="supersedes", direction=direction)
                if linked.type == "Idea")
    return found


_DEPENDENCIES_HEADER_RE = re.compile(
    r'(?im)^[ \t]*#{0,6}[ \t]*dependencies[ \t]*:?[ \t]*(.*)$')
_SINGULAR_DEPENDENCY_HEADER_RE = re.compile(
    r'(?im)^[ \t]*#{0,6}[ \t]*dependency[ \t]*:?[ \t]*(.*)$')
_HEADING_RE = re.compile(r'^[ \t]*#{1,6}[ \t]+\S')
_IDENTIFYING_DEPENDENCY_LABEL_RE = re.compile(
    r'(?i)^WP[ \t]+(?P<number>[0-9]+(?:\.[0-9]+)*)$')


@dataclass(frozen=True)
class _DependencyDeclaration:
    entry: str
    line: str
    line_number: int
    malformed_heading: bool = False


def _split_dependency_entries(fragment: str) -> list[str]:
    entries: list[str] = []
    for raw in fragment.split(","):
        entry = raw.strip()
        if entry:
            entries.append(entry)
    return entries


def _dependency_declarations(text: str) -> list[_DependencyDeclaration]:
    if not isinstance(text, str) or not text:
        return []
    lines = text.splitlines()
    declarations: list[_DependencyDeclaration] = []
    idx = 0
    while idx < len(lines):
        line = lines[idx]
        singular = _SINGULAR_DEPENDENCY_HEADER_RE.fullmatch(line)
        if singular:
            declarations.append(_DependencyDeclaration(
                entry=line.strip(), line=line.rstrip(), line_number=idx + 1,
                malformed_heading=True,
            ))
            idx += 1
            continue
        match = _DEPENDENCIES_HEADER_RE.fullmatch(line)
        if not match:
            idx += 1
            continue
        inline = match.group(1).strip()
        if inline:
            declarations.extend(
                _DependencyDeclaration(
                    entry=entry, line=line.rstrip(), line_number=idx + 1)
                for entry in _split_dependency_entries(inline)
            )
            idx += 1
            continue
        idx += 1
        while idx < len(lines) and not lines[idx].strip():
            idx += 1
        while idx < len(lines):
            entry_line = lines[idx]
            stripped = entry_line.strip()
            if not stripped or _HEADING_RE.match(entry_line):
                break
            declarations.extend(
                _DependencyDeclaration(
                    entry=entry, line=entry_line.rstrip(),
                    line_number=idx + 1)
                for entry in _split_dependency_entries(stripped)
            )
            idx += 1
    return declarations


def _normalized_dependency_entry(entry: str) -> str:
    normalized = entry.strip()
    if (len(normalized) >= 2 and normalized.startswith("`")
            and normalized.endswith("`")
            and "`" not in normalized[1:-1]):
        normalized = normalized[1:-1].strip()
    return normalized


def parse_dependency_entries(text: str) -> list[str]:
    """Entries named under idea text's ``Dependencies`` sections.

    Mirrors the ``## Dependencies`` convention already used for task/idea
    predecessors across this repo's planning docs: a heading (inline or
    followed by a comma-separated list) naming other work by graph id or by
    the identifying label (e.g. ``WP 3.1``) that already appears in Idea and
    Mission text.
    """
    return [
        _normalized_dependency_entry(declaration.entry)
        for declaration in _dependency_declarations(text)
        if not declaration.malformed_heading
    ]


def _identifying_label_pattern(entry: str) -> re.Pattern | None:
    match = _IDENTIFYING_DEPENDENCY_LABEL_RE.fullmatch(entry)
    if match is None:
        return None
    number = re.escape(match.group("number"))
    return re.compile(
        rf'(?i)(?<![A-Za-z0-9])WP[ \t]+{number}(?![A-Za-z0-9.])')


def _dependency_entry_kind(graph, entry: str) -> str:
    entry = _normalized_dependency_entry(entry)
    direct = graph.get(entry) if entry else None
    if direct is not None and direct.type in ("Idea", "Mission"):
        return "exact_id"
    if _IDENTIFYING_DEPENDENCY_LABEL_RE.fullmatch(entry):
        return "identifying_label"
    return "unparseable_entry"


def unparseable_dependency_entries(graph, text: str) -> list[dict]:
    """Line-specific malformed dependency declarations in ``text``."""
    findings = []
    for declaration in _dependency_declarations(text):
        if (not declaration.malformed_heading
                and _dependency_entry_kind(graph, declaration.entry)
                != "unparseable_entry"):
            continue
        reason = (
            "singular Dependency heading is invalid; use Dependencies"
            if declaration.malformed_heading else
            "entry is not an exact live Idea or Mission ID or a WP label"
        )
        findings.append({
            "type": "unparseable_entry",
            "entry": declaration.entry,
            "line": declaration.line,
            "line_number": declaration.line_number,
            "reason": reason,
        })
    return findings


def _resolve_dependency_node(graph, entry: str, *, depending_idea=None):
    """A Dependencies entry resolved to a live graph Idea or Mission."""
    entry = _normalized_dependency_entry(entry)
    if not entry:
        return None
    direct = graph.get(entry)
    if direct is not None and direct.type in ("Idea", "Mission"):
        return direct
    label_pattern = _identifying_label_pattern(entry)
    if label_pattern is None:
        return None
    candidates = []
    for node_type in ("Idea", "Mission"):
        for node in iter_select(graph, node_type):
            if depending_idea is not None and node.id == depending_idea.id:
                continue
            label = str(
                node.payload.get("text") or node.payload.get("goal")
                or node.payload.get("title") or "")
            if label and label_pattern.search(label):
                candidates.append(node)
    return candidates[0] if len(candidates) == 1 else None


_GROOM_RETIREMENT_PREFIX = (
    "owner-confirmed retirement from queue grooming suggestion")
# queue_groom_dependencies writes this prefix. Such a reason quotes the dead
# dependency's own reason, so it is never read as landing or re-queue text.
_DEPENDENCY_DEAD_PREFIX = "queue grooming: dependency retired without landing"
_LANDED_REASON_PREFIX_RE = re.compile(
    r"(?i)^(?:already[ \t]+delivered|delivered|shipped)\b")
_LANDED_REASON_RE = re.compile(
    r"(?i:\breached[ \t]+MERGED\b|\bmerge[ \t]+memory\b"
    r"|\bPR[ \t]*#?[ \t]*[0-9]+\b|\bpull/[0-9]+\b)"
    r"|(?<![0-9A-Za-z])(?=[0-9a-f]*[a-f])(?=[0-9a-f]*[0-9])[0-9a-f]{7,40}"
    r"(?![0-9A-Za-z])")
_NOT_LANDED_REASON_RE = re.compile(
    r"(?i)\b(?:not|never|without)\b[^.;:,]{0,24}?"
    r"\b(?:land(?:ed|ing)?|merg(?:e|ed|ing)|deliver(?:ed|y)?|ship(?:ped)?)\b"
    r"|\bunmerged\b")
_REQUEUED_REASON_RE = re.compile(r"(?i)\bre-?queued\b")
_MOVED_REASON_RE = re.compile(r"(?i)\b(?:re-?queued|superseded)\b")


def _retired_family_head(graph, node):
    """The retired revision in ``node``'s supersedes family, if any."""
    for family_id in _idea_family_ids(graph, node):
        member = graph.get(family_id)
        if member is not None and member.payload.get("status") == "retired":
            return member
    return None


def _retired_with_landing_record(member) -> bool:
    """Structured ``retirement_evidence``, or the machine-written groom prefix
    that queue-groom retirements carried before that field existed (it always
    cites origin/main evidence)."""
    if member.payload.get("retirement_evidence"):
        return True
    reason = str(member.payload.get("retirement_reason") or "")
    return reason.startswith(_GROOM_RETIREMENT_PREFIX)


def _reason_cites_landing(reason: str) -> bool:
    """Whether a free-text retirement reason cites delivery evidence.

    Operators retire delivered work with reasons such as "Delivered by
    mission ... (PR 1300, merged ...)" or "Shipped: ..." (2026-11-02: three
    queued Ideas were dropped because only structured evidence counted).
    A re-queued Idea did not land, and a negated mention ("closed unmerged")
    is not evidence.
    """
    reason = reason.strip()
    if reason.startswith(_DEPENDENCY_DEAD_PREFIX) or _REQUEUED_REASON_RE.search(reason):
        return False
    if _LANDED_REASON_PREFIX_RE.match(reason):
        return True
    return (not _NOT_LANDED_REASON_RE.search(reason)
            and _LANDED_REASON_RE.search(reason) is not None)


def _moved_successors(graph, retired, exclude: set[str]) -> list:
    """Idea successors a re-queued or superseded retirement reason names.

    A fresh re-queue starts a new lifecycle with no supersedes edge, so the
    reason text is the only link (E22, 2026-11-02). Ideas in ``exclude`` (the
    retired family and families already followed) are skipped."""
    reason = str(retired.payload.get("retirement_reason") or "")
    if reason.startswith(_DEPENDENCY_DEAD_PREFIX) or not _MOVED_REASON_RE.search(reason):
        return []
    successors, covered = [], set(exclude)
    for token in _GRAPH_ID_RE.findall(reason):
        node = graph.get(token)
        if node is None or node.type != "Idea" or node.id in covered:
            continue
        covered |= _idea_family_ids(graph, node)
        successors.append(node)
    return successors


def _dependency_idea_state(graph, node, seen: frozenset = frozenset()) -> str:
    """``landed``, ``alive`` or ``dead`` for a dependency Idea's lifecycle.

    A retirement that names a re-queued or superseded successor Idea is
    judged by that successor: met when it lands, waiting while it lives, and
    dead only when it is dead too."""
    family = _idea_family_ids(graph, node)
    if _open_requirements(graph, family):
        # A merged piece of a partly delivered Idea does not meet its dependents.
        return "alive"
    if _merged_origin_ideas(graph) & family:
        return "landed"
    retired = _retired_family_head(graph, node)
    if retired is None:
        return "alive"
    if _retired_with_landing_record(retired):
        return "landed"
    seen = seen | family
    successors = _moved_successors(graph, retired, set(seen))
    if successors:
        states = {_dependency_idea_state(graph, item, seen) for item in successors}
        if "alive" in states:
            return "alive"
        return "landed" if states == {"landed"} else "dead"
    return "landed" if _reason_cites_landing(
        str(retired.payload.get("retirement_reason") or "")) else "dead"


def _merged_mission_ids(graph) -> set[str]:
    """Missions the workflow projection records as MERGED.

    A Mission node's payload never carries workflow state (the reducer owns
    it), so reading ``payload["state"]`` never matched: deploy-gate step 2/8
    stayed "blocked by the dependency record" after step 1 merged
    (2026-09-10)."""
    from .storage.brain_planning import merged_mission_ids
    return merged_mission_ids(graph)


def _merged_origin_ideas(graph) -> frozenset:
    """Origin Idea ids of every MERGED Mission, cached on the graph per merged set.

    Resolving the origin of every merged Mission costs several queries each;
    doing it per dependency of every Idea made the Operator's progress pass
    take about a minute per target on the hosted core (2026-10-13).
    """
    merged = frozenset(_merged_mission_ids(graph))
    cached = _MERGED_ORIGIN_CACHE.get(merged)
    if cached is not None:
        return cached
    origins = set()
    for mission_id in sorted(merged):
        # A resolved origin never changes, so one new merge costs one
        # Mission's lookup, not every merged Mission's again. The full walk
        # per merge, in each process, loaded the core database (2026-11-10).
        origin_id = _MISSION_ORIGIN_CACHE.get(mission_id)
        if origin_id is None:
            # A Mission with no origin is asked again only after an hour.
            if time.monotonic() < _MISSION_ORIGIN_MISSES.get(mission_id, 0.0):
                continue
            mission = graph.get(mission_id)
            origin = resolve_origin_idea(graph, mission) \
                if mission is not None and mission.type == "Mission" else None
            if origin is None:
                _MISSION_ORIGIN_MISSES[mission_id] = time.monotonic() + 3600.0
                continue
            origin_id = _MISSION_ORIGIN_CACHE[mission_id] = origin.id
        origins.add(origin_id)
    result = frozenset(origins)
    # Mission ids are ULIDs, so one merged set names one set of Missions and
    # their origins never change: the set itself is a sound cache key.
    while len(_MERGED_ORIGIN_CACHE) >= 4:
        _MERGED_ORIGIN_CACHE.pop(next(iter(_MERGED_ORIGIN_CACHE)))
    _MERGED_ORIGIN_CACHE[merged] = result
    return result


_MERGED_ORIGIN_CACHE: dict = {}
_MISSION_ORIGIN_CACHE: dict[str, str] = {}
_MISSION_ORIGIN_MISSES: dict[str, float] = {}


def _dependency_state(graph, node) -> str:
    """``landed``, ``alive`` or ``dead`` for a resolved Dependencies target."""
    if node.type == "Mission":
        return "landed" if node.id in _merged_mission_ids(graph) else "alive"
    if node.type == "Idea":
        return _dependency_idea_state(graph, node)
    return "landed"


def unmet_dependencies(graph, idea) -> list[dict]:
    """Text-declared Dependencies entries on ``idea`` still unmerged.

    Malformed legacy entries remain visible as typed findings. Valid WP labels
    that do not uniquely resolve are not a general dependency graph and retain
    the existing no-match behavior.
    """
    if idea is None or idea.type != "Idea":
        return []
    text = str(idea.payload.get("text") or "")
    unmet = []
    for declaration in _dependency_declarations(text):
        entry = _normalized_dependency_entry(declaration.entry)
        if (declaration.malformed_heading
                or _dependency_entry_kind(graph, entry)
                == "unparseable_entry"):
            reason = (
                "singular Dependency heading is invalid; use Dependencies"
                if declaration.malformed_heading else
                "entry is not an exact live Idea or Mission ID or a WP label"
            )
            unmet.append({
                "type": "unparseable_entry",
                "entry": declaration.entry,
                "line": declaration.line,
                "line_number": declaration.line_number,
                "reason": reason,
            })
            continue
        node = _resolve_dependency_node(
            graph, entry, depending_idea=idea)
        if node is None:
            continue
        state = _dependency_state(graph, node)
        if state != "landed":
            retired = (_retired_family_head(graph, node)
                       if node.type == "Idea" else None)
            if state == "dead":
                reason = (
                    f"{entry!r} was retired without landing evidence; this "
                    "dependency can never merge — resolve the contradiction "
                    "(re-queue the dependency or drop the Dependencies entry)")
            elif retired is not None:
                reason = (f"{entry!r} was re-queued; its successor Idea has "
                          "not reached merged/delivered status")
            else:
                reason = f"{entry!r} has not reached merged/delivered status"
            unmet.append({
                "entry": entry, "node_id": node.id, "node_type": node.type,
                "reason": reason,
            })
    return unmet


def dead_dependencies(graph, idea) -> list[dict]:
    """Unmet entries whose dependency Idea was retired without landing evidence.

    Such an entry can never merge, so the depending Idea can never plan; the
    queue groom retires it with the entry and the dependency's own retirement
    reason named (owner ruling 2026-10-13: 21 of 60 autopilot targets were
    stuck on these). A dependency re-queued to a live successor is not dead.
    """
    dead = []
    for finding in unmet_dependencies(graph, idea):
        if finding.get("node_type") != "Idea":
            continue
        node = graph.get(str(finding.get("node_id") or ""))
        if node is None or _dependency_idea_state(graph, node) != "dead":
            continue
        retired = _retired_family_head(graph, node)
        dead.append({**finding, "retired_id": retired.id, "retired_reason": str(
            retired.payload.get("retirement_reason") or "").strip()[:200]})
    return dead


DEPENDENCY_UNMET_ATTENTION_THRESHOLD = 3
_DEPENDENCY_STREAK_EVENT = "operator_brain.dependency_unmet_streak"


def record_dependency_unmet(graph, idea_id: str) -> int:
    """Durably bump the consecutive plan_dependency_unmet streak for an Idea.

    Returns the new consecutive count. The streak survives restarts because
    it lives in Event nodes; `clear_dependency_unmet_streak` resets it when
    a plan for the Idea actually succeeds.
    """
    current = dependency_unmet_streak(graph, idea_id)
    count = current + 1
    graph.put_node("Event", {
        "kind": _DEPENDENCY_STREAK_EVENT,
        "idea_id": idea_id,
        "consecutive": count,
    }, {"creator": "agentos-brain"})
    return count


def clear_dependency_unmet_streak(graph, idea_id: str) -> None:
    """Reset the streak after a successful plan; no-op when already clear."""
    if dependency_unmet_streak(graph, idea_id) == 0:
        return
    graph.put_node("Event", {
        "kind": _DEPENDENCY_STREAK_EVENT,
        "idea_id": idea_id,
        "consecutive": 0,
    }, {"creator": "agentos-brain"})


def dependency_unmet_streak(graph, idea_id: str) -> int:
    """The Idea's current consecutive rejection count (0 when clear)."""
    for event in graph.events_matching(
            kind=_DEPENDENCY_STREAK_EVENT, limit=1000):
        if event.payload.get("idea_id") == idea_id:
            return int(event.payload.get("consecutive") or 0)
    return 0


_LANE_MANDATE_PHRASES = (
    "requires approval pin", "requires an approval pin",
    "approval pin required", "approval-pin required",
    "guarded lane required", "requires the guarded lane",
    "requires guarded lane", "must stay guarded", "must remain guarded",
    "pin to the guarded lane", "pin to guarded lane",
    "lane: guarded", "lane mandate: guarded",
)


def _states_guarded_lane_mandate(text: str) -> bool:
    """Whether idea text states a guarded-lane / approval-pin mandate."""
    if not isinstance(text, str) or not text:
        return False
    lowered = text.lower()
    return any(phrase in lowered for phrase in _LANE_MANDATE_PHRASES)


def _family_states_guarded_lane_mandate(graph, family_ids) -> bool:
    for idea_id in family_ids:
        node = graph.get(idea_id)
        if (node is not None and node.type == "Idea"
                and _states_guarded_lane_mandate(
                    str(node.payload.get("text") or ""))):
            return True
    return False


def _mission_workflow_mode(mission) -> str:
    """The mission's live workflow lane, read-only via service.py's own rule.

    Imported locally: MissionService imports this module to acquire the
    ServiceMixin, so a module-level import would be circular.
    """
    from .service import MissionService
    fast = MissionService._fast_path_for(dict(mission.payload))
    return workflow_profiles_mod.selected_mode(
        policy_mod.workflow_mode(), fast_path=fast)


def _goal_identity(goal, *, brain_epoch: int, actor: str) -> bool:
    return bool(goal is not None and goal.type == "Memory"
                and goal.provenance.get("creator") == actor
                and "standing-intent" in (goal.payload.get("tags") or [])
                and f"brain-epoch-{brain_epoch}" in (goal.payload.get("tags") or []))


def _active_goal(graph, goal, *, brain_epoch: int, actor: str) -> bool:
    if not _goal_identity(goal, brain_epoch=brain_epoch, actor=actor):
        return False
    superseding = [
        node for _, node in graph.neighbors(
            goal.id, edge_type="supersedes", direction="in")
        if node.type == "Memory"
    ]
    if superseding:
        return False
    # An equivalently keyed lookup to graph.py's latest_diagnosis: the
    # kind/goal-id/epoch/role/creator predicates all apply inside SQLite
    # before the single-row bound, so the latest lifecycle fact stays
    # findable no matter how much unrelated Event traffic followed it.
    lifecycle = graph.events_with_kind_prefix(
        kind_prefix="operator_brain.goal_lifecycle",
        payload_equals={"goal_id": goal.id, "brain_epoch": brain_epoch,
                        "agent_role": "operator"},
        creator=actor, limit=1, newest_first=True)
    latest = lifecycle[0] if lifecycle else None
    return latest is None or latest.payload.get("action") in {None, "resume"}


OWNER_CHANNEL = "browser"
#: The owner's own device on the Agent API (a principal the owner marked as
#: theirs from the host CLI). Stamped by the route, never by the caller.
NATIVE_CHANNEL = "native"
OWNER_CHANNELS = frozenset({OWNER_CHANNEL, NATIVE_CHANNEL})


def owner_channel_for(principal) -> str | None:
    """The channel an Agent API answer records: native for a principal the
    owner marked as their own device, nothing for any other token."""
    return NATIVE_CHANNEL if getattr(principal, "owner", False) is True else None


def _owner_creator(creator: object, *, actor: str) -> bool:
    """The one rule for "a person, not the machine": not the Brain, not
    the service, not a policy actor, not empty. A machine's annotated
    name ("operator-brain (re-queued: ...)") is still the machine."""
    name = str(creator or "")
    base = name.split(" (", 1)[0]
    return bool(name) and base != actor and base not in _INTERNAL_ACTORS \
        and not name.startswith("policy:")


def same_person(left: object, right: object) -> bool:
    """Whether two identity strings name one person. The cockpit knows the
    owner as the loopback user ("brian") on the laptop and as the
    Tailscale login ("brian@github") from a phone; the local part is the
    person. Whoever holds that person's own Agent API token is that
    person too: a credential is an identity, not a second actor."""
    a, b = str(left or ""), str(right or "")
    return bool(a) and bool(b) and (
        a.split("@", 1)[0].casefold() == b.split("@", 1)[0].casefold())


_PREPARED_OBSERVATIONS = threading.local()


@contextmanager
def prepared_approval_observations(observations: Mapping[str, object] | None):
    """Serve observations made before a write lock to evaluations on this thread.

    The amendment service computes ``approval_observations`` outside its
    transaction and adopts the published view inside it. The evaluation
    uses them only for the mission whose digest they carry.
    """
    previous = getattr(_PREPARED_OBSERVATIONS, "value", None)
    _PREPARED_OBSERVATIONS.value = observations
    try:
        yield
    finally:
        _PREPARED_OBSERVATIONS.value = previous


def _prepared_observations(payload: Mapping[str, object],
                           observations: Mapping[str, object] | None = None):
    """The given or thread-prepared observations, only if bound to this mission's digest."""
    prepared = (observations if observations is not None
                else getattr(_PREPARED_OBSERVATIONS, "value", None))
    if (not isinstance(prepared, Mapping)
            or prepared.get("mission_digest") != mission_digest(dict(payload))):
        return None
    return prepared


# -- repository inputs of the prepared observations ----------------------
#
# The checks read mutable repository files. Their identities are captured
# before the checks run, keyed by the logical path, with the path's resolved
# target and its content digest, so a commit made later can confirm with
# file reads alone that the observations still describe the repository.
# A symlink retargeted to an unchanged file is caught by the target.

_STATIC_INPUTS = (static_facts.GATE_MANIFEST, static_facts.SLOPCHECK_BASELINES,
                  static_facts.PROOF_MANIFEST, static_facts.GATE_REGISTRY)


def registered_test_sources(commands) -> list[str]:
    """``tests/<module>.py`` for every unittest module a verification command names."""
    sources = []
    for command in commands or []:
        tokens = [str(token) for token in command or []]
        if "-m" not in tokens or tokens[tokens.index("-m") + 1:][:1] != ["unittest"]:
            continue
        for token in tokens[tokens.index("-m") + 2:]:
            if token.startswith("tests.") or token.startswith("tests/"):
                module = token.replace("/", ".").removesuffix(".py").split(".", 2)[1]
                sources.append(f"tests/{module}.py")
    return sorted(set(sources))


def approval_input_paths(payload: Mapping[str, object]) -> list[str]:
    """The repository paths the preflight and the policy checks read for this payload.

    Contract (coordinator decision, 2026-10-09): this list binds the files
    the checks read directly. Helper modules those files import and the
    descendants of a directory path are not bound. The window is
    preparation to commit. A stale result can at worst waste one run: the
    checks decide verification readiness, never authority. Policy, workflow
    mode, guarded paths, risk tier, grant and base commit are read live
    inside the commit, and the run's contained verification checks
    readiness again.
    """
    from .mission_contract import mission_contract
    contract = mission_contract(payload)
    return sorted({*_STATIC_INPUTS,
                   *registered_test_sources(contract.verification_commands),
                   *contract.writable_paths})


def input_identity(path: str) -> str:
    """The content identity of one repository input, read directly with no process."""
    try:
        if os.path.isdir(path):
            listing = "\0".join(sorted(os.listdir(path))).encode("utf-8", "surrogateescape")
            return "dir:" + hashlib.sha256(listing).hexdigest()
        digest = hashlib.sha256()
        with open(path, "rb") as stream:
            for chunk in iter(lambda: stream.read(1 << 20), b""):
                digest.update(chunk)
        return "file:" + digest.hexdigest()
    except FileNotFoundError:
        return "missing"
    except OSError as exc:
        return "unreadable:" + type(exc).__name__


def _input_record(path: str) -> dict[str, str]:
    return {"target": os.path.realpath(path), "identity": input_identity(path)}


def input_identities(repo_root: str, paths) -> dict[str, dict[str, str]]:
    """Capture every input's resolved target and content, keyed by its logical path."""
    return {logical: _input_record(logical) for logical in sorted(
        {path if os.path.isabs(path) else os.path.join(repo_root, path) for path in paths})}


def changed_inputs(observations: Mapping[str, object]) -> list[str]:
    """Inputs whose target or content differs from the capture; file reads only, no process."""
    inputs = observations.get("inputs") or {}
    return sorted(path for path, record in inputs.items() if _input_record(path) != record)


# -- repository identity, resolved before a write lock --------------------
#
# Identity resolution reads the checkout's git configuration and may fall
# back to a git process on its probe thread when the origin is not literal
# in that file. A caller that will hold the workspace write lock resolves
# first and keeps the identities of what the resolver read; inside the
# lock it only confirms that those files did not change.

_INCLUDE_DEPTH_LIMIT = 10
_UNOBSERVABLE = "brain.delegation.repository_identity_unobservable"


def _config_chain(config_path: str, *, depth: int = 0, seen: tuple = ()) -> list[str]:
    """Every git config file the resolver reads, following ``include.path`` as git does.

    A path is relative to the file that names it; ``~`` expands; a missing
    include is ignored by git and stays bound as missing here. The chain
    refuses what cannot be captured without git: a depth beyond git's own
    limit, a cycle, an unreadable file, or an ``includeIf`` whose condition
    only git can evaluate.
    """
    resolved = os.path.realpath(config_path)
    if resolved in seen:
        raise DelegationError(_UNOBSERVABLE, f"include cycle at {config_path}")
    if depth > _INCLUDE_DEPTH_LIMIT:
        raise DelegationError(_UNOBSERVABLE, f"include depth beyond {_INCLUDE_DEPTH_LIMIT} at {config_path}")
    chain = [config_path]
    try:
        with open(config_path, encoding="utf-8") as stream:
            lines = stream.read().splitlines()
    except FileNotFoundError:
        return chain
    except (OSError, UnicodeError) as exc:
        raise DelegationError(_UNOBSERVABLE, f"{config_path}: {type(exc).__name__}") from exc
    section = None
    for raw in lines:
        line = raw.strip()
        if not line or line[0] in "#;":
            continue
        if line.startswith("["):
            section = line[1:line.index("]")].strip() if "]" in line else line[1:]
            if section.startswith("includeIf"):
                raise DelegationError(_UNOBSERVABLE, f"{config_path}: includeIf needs git to evaluate")
            continue
        key, separator, value = line.partition("=")
        if section == "include" and separator and key.strip() == "path":
            target = os.path.expanduser(value.strip().strip('"'))
            chain.extend(_config_chain(os.path.join(os.path.dirname(config_path), target),
                                       depth=depth + 1, seen=(*seen, resolved)))
    return chain


def repository_identity_inputs(root: str, alias_map_path=None) -> list[str]:
    """The files identity resolution reads: the common config, its include chain, the alias map.

    A linked worktree's ``.git`` is a file that names the git directory, so
    it is an input too; a ``.git`` directory's listing is not, since git
    housekeeping such as packing refs changes it without touching identity.
    """
    config = str(repo_identity._git_config_for_checkout(root))
    marker = os.path.join(root, ".git")
    paths = _config_chain(config)
    if os.path.isfile(marker):
        paths.append(marker)
    if alias_map_path:
        paths.append(str(alias_map_path))
    return paths


def captured_repository_identity(root, *, alias_map_path=None) -> dict:
    """Resolve the identity fresh before a write lock, keeping the identities of what it reads.

    The inputs are captured first, so a change during the resolution is
    caught too. The resolution bypasses the service cache, whose key does
    not see an included config: it is one git call at most, outside the
    lock. The stat version is that cache's key, kept so the captured answer
    can be remembered there for the lock.
    """
    root, alias = str(root), (str(alias_map_path) if alias_map_path else os.devnull)
    inputs = input_identities(root, repository_identity_inputs(root, alias_map_path))
    version = repo_identity.repository_identity_version(root, alias)
    identity = repo_identity.resolve_repository_identity(root, alias_map_path=alias_map_path)
    return {"identity": identity, "inputs": inputs, "version": version,
            "root": root, "alias_map_path": alias}


def repository_identity_moved(captured: Mapping[str, object]) -> list[str]:
    """What changed since the capture, by content, target or stat version; no process."""
    changed = changed_inputs(captured)
    if repo_identity.repository_identity_version(
            captured["root"], captured["alias_map_path"]) != captured["version"]:
        changed.append("repository_identity_version")
    return changed


def remember_repository_identity(service, captured: Mapping[str, object]) -> str:
    """Make a captured identity the service's cached answer for its unchanged inputs.

    Called inside the lock after ``repository_identity_moved`` found nothing,
    so a fence that resolves through the service finds the answer resolved
    before the lock instead of starting git, even if the cache was emptied
    in between.
    """
    cache = getattr(service, "_repository_identity_cache", None)
    if isinstance(cache, dict):
        cache[(captured["root"], captured["version"])] = captured["identity"]
    return captured["identity"]


def _owner_answer(graph, decision, *, actor: str):
    answers = sorted((
        node for _, node in graph.neighbors(
            decision.id, edge_type="answers", direction="in")
        if node.type == "Answer"
    ), key=lambda node: node.id)
    if len(answers) != 1:
        return None
    answer = answers[0]
    creator = str(answer.provenance.get("creator") or "")
    # Only a person delegates: the browser route stamps its channel, and the
    # Agent API stamps "native" only for a principal the owner marked as
    # their own device from the host, so an ordinary token cannot
    # self-authorize.
    if (answer.payload.get("choice") != "authorize"
            or creator != answer.payload.get("approver")
            or answer.provenance.get("channel") not in OWNER_CHANNELS
            or not _owner_creator(creator, actor=actor)):
        return None
    return answer


def _answer_owner(answer) -> str | None:
    return (str(answer.provenance.get("creator") or "") or None
            if answer is not None else None)


def _idea_repo_root(idea) -> str:
    repository = idea.payload.get("repository")
    return str(idea.payload.get("repository_root")
               or (repository.get("root")
                   if isinstance(repository, Mapping) else "") or "")


def owner_queued(graph, idea, *, actor: str, repo_root: str,
                 owner: str | None = None, repository_matches=None) -> bool:
    """Whether an Idea was queued by the owner into this repository.

    Judged on the Idea family's ROOT creator: a re-queued head carries a
    mutated creator ("operator-brain (re-queued: ...)") that is not in the
    internal list, so the head can never launder a machine-queued idea.
    With ``owner`` (the person who answered the grant) the root must be
    that same person; without it, any person. The head may be a verbatim
    machine copy (a re-queue, a planning claim) or the owner's own
    revision, never another actor's rewrite of the owner's words.
    """
    if idea is None or idea.type != "Idea":
        return False
    family = _idea_family_ids(graph, idea)
    root = graph.get(min(family)) if family else None
    if root is None:
        return False
    root_creator = root.provenance.get("creator")
    in_repo = repository_matches if repository_matches is not None else (
        lambda recorded: recorded == str(repo_root or ""))
    parent = root.payload.get("parent_project")
    if parent and root_creator in _INTERNAL_ACTORS:
        # A group the planner wrote from an owner's project brief carries the
        # owner's authority, as a spec written from the owner's idea does, so
        # long as no other person rewrote it. One level only: a project never
        # has a parent of its own.
        project = graph.get(str(parent))
        if project is None or project.type != "Idea" or project.payload.get("parent_project"):
            return False
        project_root = graph.get(min(_idea_family_ids(graph, project)))
        person = (project_root.provenance.get("creator") if owner is None else owner) if project_root else None
        return bool(person and owner_queued(
            graph, project, actor=actor, repo_root=repo_root, owner=owner,
            repository_matches=repository_matches)
            and _family_written_by(graph, family, person, actor=actor)
            and in_repo(_idea_repo_root(idea)) and in_repo(_idea_repo_root(root)))
    person = root_creator if owner is None else owner
    return (_owner_creator(root_creator, actor=actor)
            and same_person(root_creator, person)
            and _family_written_by(graph, family, person, actor=actor)
            and bool(in_repo(_idea_repo_root(idea)))
            and bool(in_repo(_idea_repo_root(root))))


def _family_written_by(graph, family, person, *, actor: str) -> bool:
    """Every revision in the family is a machine copy or the person's own
    words; one rewrite by another actor taints the whole family."""
    for member_id in family:
        member = graph.get(member_id)
        creator = member.provenance.get("creator") if member else None
        if (_owner_creator(creator, actor=actor)
                and not same_person(creator, person)):
            return False
    return True


def _bound_to_goal(graph, payload, node_ids, *, actor, before_id=None):
    return any(event.payload.get("target_id") in node_ids for event in iter_select(
        graph, "Event", payload={
            "kind": GOAL_TARGET_KIND, "goal_id": payload.get("goal_id"),
            "agent_role": "operator", "brain_epoch": payload.get("brain_epoch"),
            "repo_root": payload.get("repo_root"),
        }, provenance={"creator": actor}, before=before_id))


def _granted_ideas(graph, payload: Mapping[str, object], family: set[str],
                   *, actor: str, owner: str | None, before_id=None) -> set[str]:
    """The members of an Idea family one grant covers.

    Exact scope: the intersection with the named ids. Repository scope:
    the whole family when its root was queued by the grant's owner into
    the grant's repository, else nothing.
    """
    if payload.get("scope_kind") == SCOPE_GOAL_BOUND:
        return set(family) if _bound_to_goal(
            graph, payload, family, actor=actor, before_id=before_id) else set()
    scope_kind = payload.get("scope_kind", SCOPE_EXACT)
    if scope_kind in REPOSITORY_SCOPES:
        root = graph.get(min(family)) if family else None
        if root is None or not owner:
            return set()
        matches = _grant_repository_matcher(payload)
        if scope_kind == SCOPE_REPOSITORY_ALL:
            return set(family) if (root.type == "Idea" and matches(_idea_repo_root(root))
                                   and str(root.provenance.get("creator") or "")) else set()
        return set(family) if owner_queued(
            graph, root, actor=actor, owner=owner,
            repo_root=str(payload.get("repo_root") or ""),
            repository_matches=matches) else set()
    return set(family) & _stored_ids(payload, "idea_ids")


def _grant_repository_matcher(payload):
    """Whether a recorded checkout root is the grant's repository.

    The exact recorded root always matches. Another root matches only when
    the owner-managed alias map resolves it to the grant's repository
    identity, so a checkout recorded on another host still belongs here.
    """
    grant_root = str(payload.get("repo_root") or "")
    identity = str(payload.get("repository_identity") or "")

    def matches(root: str) -> bool:
        if not root:
            return False
        if root == grant_root:
            return True
        if not identity:
            return False
        try:
            from .paths import state_root
            from .repo_identity import ALIAS_MAP_FILENAME, resolve_repository_identity
            return resolve_repository_identity(
                root, alias_map_path=state_root() / ALIAS_MAP_FILENAME) == identity
        except Exception:
            return False
    return matches


def plan_action_mission_id(graph, event) -> str | None:
    """The Mission one successful ``plan_queued`` action Event produced.

    A synchronous planning call records ``result.mission_id`` directly. The
    durable job path (the production shape since the 2026-08-23 restart
    incident) records only ``result.job_id``; the Mission id then lives in
    the settled job's stored planner view. Resolve both; fail closed.
    """
    target = event.payload.get("target")
    idea_id = target.get("idea_id") if isinstance(target, Mapping) else None
    from .storage.brain_planning import plan_result
    return plan_result(graph, event.payload.get('result'),
                       idea_id=idea_id if isinstance(idea_id, str) else None)


def plan_result_mission_id(db, result, *, idea_id: str | None = None) -> str | None:
    """Mission id named by one recorded planning ``result`` (direct or via
    its settled durable job), over a raw SQLite connection."""
    if not isinstance(result, Mapping):
        return None
    mission_id = result.get("mission_id")
    if isinstance(mission_id, str) and mission_id:
        return mission_id
    job_id = result.get("job_id")
    if not isinstance(job_id, str) or not job_id:
        return None
    return settled_job_mission_id(db, job_id, idea_id=idea_id)


def settled_job_mission_id(db, job_id: str, *, idea_id: str | None = None) -> str | None:
    """The Mission id a settled ``plan_queued_idea`` job's stored planner
    view names.

    Takes a raw SQLite connection so read-only tooling can share the exact
    resolution rule. The job must be a queued-idea planning of ``idea_id``
    when one is supplied. Unsettled jobs, other kinds, and malformed views
    all resolve to ``None``.
    """
    row = db.execute(
        "SELECT j.result_json AS result_json, "
        "json_extract(j.request_json,'$.idea_id') AS idea_id "
        "FROM planning_jobs j "
        "JOIN planning_job_attempts a ON a.job_id=j.job_id "
        "AND a.attempt=j.current_attempt "
        "WHERE j.job_id=? AND j.kind='plan_queued_idea' "
        "AND a.status='done'",
        (job_id,),
    ).fetchone()
    if row is None or not row["result_json"]:
        return None
    if idea_id is not None and row["idea_id"] != idea_id:
        return None
    try:
        settled = json.loads(row["result_json"])
    except ValueError:
        return None
    if not isinstance(settled, Mapping):
        return None
    settled_id = settled.get("mission_id")
    if isinstance(settled_id, str) and settled_id:
        return settled_id
    # The planner asked questions instead: the job settled on a
    # Conversation, and the Mission arrives later from the answered
    # revision of that same conversation family.
    conversation_id = settled.get("conversation_id")
    return (conversation_family_mission_id(db, conversation_id)
            if isinstance(conversation_id, str) and conversation_id else None)


def conversation_family_mission_id(db, conversation_id: str) -> str | None:
    """The newest Mission proposed by any revision of one planning
    conversation, over a raw SQLite connection; None when none exists."""
    family, frontier = set(), [conversation_id]
    while frontier:
        current = frontier.pop()
        if current in family:
            continue
        family.add(current)
        rows = db.execute(
            "SELECT src, dst FROM edges WHERE type='supersedes' "
            "AND (src=? OR dst=?)", (current, current)).fetchall()
        frontier.extend(other for row in rows for other in (row[0], row[1])
                        if other not in family)
    marks = ",".join("?" for _ in family)
    row = db.execute(
        f"SELECT e.dst FROM edges e JOIN nodes n ON n.id=e.dst "
        f"WHERE e.type='proposes' AND n.type='Mission' AND e.src IN ({marks}) "
        "ORDER BY e.dst DESC LIMIT 1", tuple(family)).fetchone()
    return row[0] if row else None


def _family_reach(graph, idea_ids) -> set[str]:
    """Every Idea in the families of ``idea_ids``."""
    reach: set[str] = set()
    for idea_id in idea_ids:
        if idea_id not in reach:
            reach |= _idea_family_ids(graph, graph.get(idea_id))
    return reach


def _planned_under_goal(
    graph, *, mission_id: str, goal_id: str, allowed_ideas: set[str], actor: str,
    brain_epoch: int, before_id: str | None = None,
) -> bool:
    events = list(iter_select(graph, 'Event', payload={'kind': 'operator_brain.action',
        'action': 'plan_queued', 'standing_intent_id': goal_id, 'brain_epoch': brain_epoch,
        'agent_role': 'operator', 'status': 'success'}, provenance={'creator': actor},
        before=before_id))
    # A family is a whole supersession component, the same from any member,
    # so it meets ``allowed_ideas`` exactly when its Idea lies in an allowed
    # Idea's family. One walk of those replaces a walk per plan: the goal's
    # 173 plans held the commit-order lock 23-46 s per claim on 2026-11-06.
    reach = None
    for event in events:
        target = event.payload.get("target")
        if not isinstance(target, Mapping):
            continue
        if target.get("idea_id") not in allowed_ideas:
            if reach is None:
                reach = _family_reach(graph, allowed_ideas)
            if str(target.get("idea_id") or "") not in reach:
                continue
        idea = graph.get(str(target.get("idea_id") or ""))
        # Recovery copies retain authority only through linked, unchanged text.
        covered = target.get("idea_id") in allowed_ideas or _unchanged_idea(
            graph, idea, _idea_family_ids(graph, idea) & allowed_ideas)
        if (not covered or plan_action_mission_id(graph, event) != mission_id):
            continue
        return True
    return False


def _scope_fits_goal(scope_kind, goal):
    tagged = "brain-scope:repository_owner_queued" in (goal.payload.get("tags") or [])
    if scope_kind in REPOSITORY_SCOPES:
        return tagged
    if scope_kind == SCOPE_GOAL_BOUND:
        return not tagged and not _GRAPH_ID_RE.search(str(goal.payload.get("statement") or ""))
    return scope_kind == SCOPE_EXACT


def _require_grant(
    graph, delegation: Mapping[str, object] | None, *, action_class: str,
    repository_identity: str, brain_epoch: int, actor: str,
    before_id: str | None = None, live_settings: bool = True,
):
    """The checks every grant class shares: Decision, contract, goal, answer,
    and the owner's live settings. A replay (``before_id``) judges only the
    recorded card; sensing that only reads the grant's scope passes
    ``live_settings=False``.

    Returns ``(decision, payload, goal_id, answer)`` or raises the stable
    refusal. Every uncertain fact refuses.
    """
    if not isinstance(delegation, Mapping):
        raise DelegationError("brain.delegation.binding_required")
    decision = graph.get(str(delegation.get("decision_id") or ""))
    if (decision is None or decision.type != "Decision"
            or decision.provenance.get("creator") != actor):
        raise DelegationError("brain.delegation.decision_untrusted")
    payload = decision.payload
    classes = payload.get("action_classes")
    if (payload.get("kind") != KIND
            or payload.get("delegation_contract_version") != CONTRACT_VERSION
            or payload.get("brain_epoch") != brain_epoch
            or payload.get("agent_role") != "operator"
            or payload.get("repository_identity") != repository_identity
            or not isinstance(classes, list)
            or action_class not in classes
            or any(value not in scope_action_classes(payload.get("scope_kind"))
                   for value in classes)):
        raise DelegationError("brain.delegation.contract_invalid")
    goal_id = str(payload.get("goal_id") or "")
    goal = graph.get(goal_id)
    active = (_goal_identity(goal, brain_epoch=brain_epoch, actor=actor)
              and (_goal_active_before(graph, goal, before_id=before_id,
                                       brain_epoch=brain_epoch, actor=actor)
                   if before_id else _active_goal(
                       graph, goal, brain_epoch=brain_epoch, actor=actor)))
    if not active or goal.digest != payload.get("goal_digest"):
        raise DelegationError("brain.delegation.goal_inactive", goal_id)
    scope_kind = payload.get("scope_kind", SCOPE_EXACT)
    if not _scope_fits_goal(scope_kind, goal):
        raise DelegationError("brain.delegation.contract_invalid", scope_kind)
    if not any(
            linked.id == goal_id and linked.type == "Memory"
            for _, linked in graph.neighbors(
                decision.id, edge_type="decides", direction="out")):
        raise DelegationError("brain.delegation.goal_link_missing")
    answer = _owner_answer(graph, decision, actor=actor)
    if answer is None:
        raise DelegationError("brain.delegation.not_authorized")
    if decision.id >= answer.id or (before_id and answer.id >= before_id):
        raise DelegationError("brain.delegation.contract_invalid")
    binding = approval_binding.binding_of(decision)
    if binding is not None:
        # The standing grant lives as long as its Goal; the card itself had
        # to be answered inside its window, and its digest must still name
        # this exact contract. A later policy edit does not re-ask it.
        expected = {key: payload.get(key) for key in payload
                    if key not in ("title", "question", "options", "option_labels",
                                   approval_binding.BINDING_FIELD)}
        try:
            approval_binding.revalidate(
                binding, digest=approval_binding.action_digest(expected),
                now=approval_binding.parse_time(answer.created_at),
                answered_at=answer.created_at, check_policy=False)
        except approval_binding.ApprovalBindingError as exc:
            raise DelegationError(exc.code, exc.detail) from exc
    if before_id is None and live_settings:
        _require_live_settings(action_class)
    return decision, payload, goal_id, answer


def _writable_paths(node) -> list:
    return list(node.payload.get("writable_paths") or [])


def _repository(mission) -> Mapping[str, object]:
    repository = mission.payload.get("repository")
    return repository if isinstance(repository, Mapping) else {}


def _mission_covered(graph, decision_payload: Mapping[str, object], mission,
                     *, goal_id: str, actor: str, brain_epoch: int,
                     owner: str | None, before_id: str | None = None) -> bool:
    """A grant covers a Mission it names outright, one the goal planned
    from a named Idea (by supersession family), or a Mission that supersedes
    a covered one: the successor an authorized REVISED reply creates after
    a review block is the same work under the same grant (test 6,
    2026-09-08: the Brain had to open a card to approve its own retry)."""
    if mission.id in _stored_ids(decision_payload, "mission_ids"):
        return True
    if decision_payload.get("scope_kind") == SCOPE_GOAL_BOUND and _bound_to_goal(
            graph, decision_payload, {mission.id}, actor=actor, before_id=before_id):
        return True
    named = _approval_ideas(graph, decision_payload, resolve_origin_idea(graph, mission),
                            actor=actor, owner=owner, before_id=before_id)
    if bool(named) and _planned_under_goal(
            graph, mission_id=mission.id, goal_id=goal_id, allowed_ideas=named,
            actor=actor, brain_epoch=brain_epoch, before_id=before_id):
        return True
    return any(
        _mission_covered(graph, decision_payload, prior, goal_id=goal_id,
                         actor=actor, brain_epoch=brain_epoch, owner=owner,
                         before_id=before_id)
        for _, prior in graph.neighbors(
            mission.id, edge_type="supersedes", direction="out")
        if prior.type == "Mission")


def _stored_ids(payload: Mapping[str, object], key: str) -> set[str]:
    return {
        str(value) for value in (payload.get(key) or [])
        if isinstance(value, str)
    }


def _goal_bound_mission(graph, payload, mission, *, actor) -> bool:
    return (
        payload.get("scope_kind") == SCOPE_GOAL_BOUND
        and mission is not None
        and _bound_to_goal(graph, payload, {mission.id}, actor=actor))


def _covered_idea_id(graph, payload, mission, idea, *, actor, owner) -> str:
    permitted = _granted_ideas(
        graph, payload, _idea_family_ids(graph, idea),
        actor=actor, owner=owner)
    if permitted:
        return sorted(permitted)[0]
    return idea.id if idea is not None else ""


def _approval_idea_id(
    graph, payload, mission, idea, family, *, goal_id, actor, brain_epoch,
    owner,
) -> str:
    permitted = _approval_ideas(graph, payload, idea, actor=actor, owner=owner)
    bound = _goal_bound_mission(graph, payload, mission, actor=actor)
    if not permitted and not bound:
        raise DelegationError("brain.delegation.idea_out_of_scope")
    # Named Missions alone authorize retries; approval retains Goal-planned lineage.
    if not bound and not _mission_covered(
            graph, {**payload, "mission_ids": []}, mission, goal_id=goal_id,
            actor=actor, brain_epoch=brain_epoch, owner=owner):
        raise DelegationError("brain.delegation.mission_not_goal_produced")
    return _covered_idea_id(
        graph, payload, mission, idea, actor=actor, owner=owner)


def _approval_ideas(graph, payload, idea, *, actor, owner, before_id=None):
    """Preserve named-work authority; only explicitly granted monitor repairs add derived coverage."""
    family = _idea_family_ids(graph, idea)
    named = _granted_ideas(graph, payload, family, actor=actor, owner=owner, before_id=before_id)
    if named:
        return named
    goal = _selected_monitor_goal(graph, payload)
    if goal is None:
        return set()
    derived = {_derived_idea_id(graph, event) for event in _audited_derivations(
        graph, goal.id, brain_epoch=payload.get("brain_epoch"), actor=actor, before_id=before_id)
        if event.payload["goal_delegation"]["evidence_kind"] == "operator_brain.monitor_episode"}
    return family & derived


def _selected_monitor_goal(graph, payload):
    if not payload.get("repair_monitors"):
        return None
    goal_id = payload.get("goal_id")
    goal = graph.get(goal_id) if isinstance(goal_id, str) else None
    monitors = parse_goal_contract(goal.payload.get("statement")).repair_monitors if goal else ()
    return goal if monitors and payload["repair_monitors"] == list(monitors) else None


def require_mission_approval(
    graph, *, delegation: Mapping[str, object] | None,
    mission_id: str, mission_version: str, world_digest: str,
    mission_digest: str, base_commit: str, repository_identity: str,
    brain_epoch: int, actor: str,
) -> dict[str, str]:
    """Rebuild and validate one delegated approval from immutable facts."""
    decision, payload, goal_id, answer = _require_grant(
        graph, delegation, action_class=brain_trust.CLASS_MISSION_APPROVAL,
        repository_identity=repository_identity, brain_epoch=brain_epoch,
        actor=actor)
    mission = graph.get(mission_id)
    if mission is None or mission.type != "Mission":
        raise DelegationError("brain.delegation.mission_missing", mission_id)
    if (brain_trust.enforcement_path_matches(_writable_paths(mission))
            and not protected_paths_granted(payload)):
        raise DelegationError("brain.delegation.enforcement_path")
    idea = resolve_origin_idea(graph, mission)
    family = _idea_family_ids(graph, idea)
    if (_family_states_guarded_lane_mandate(graph, family)
            or payload.get("scope_kind", SCOPE_EXACT) in REPOSITORY_SCOPES):
        # A repository grant approves only in the guarded lane: sandboxed
        # verification and a binding review are what the owner delegated.
        workflow_mode = _mission_workflow_mode(mission)
        if not workflow_profiles_mod.guarded(workflow_mode):
            raise DelegationError("brain.delegation.lane_mandate_conflict", {
                "mission_id": mission_id, "workflow_mode": workflow_mode,
            })
    idea_id = _approval_idea_id(
        graph, payload, mission, idea, family, goal_id=goal_id,
        actor=actor, brain_epoch=brain_epoch, owner=_answer_owner(answer))
    binding = DelegationBinding(
        decision_id=decision.id,
        answer_id=answer.id,
        delegated_by=str(answer.provenance["creator"]),
        goal_id=goal_id,
        goal_digest=str(payload["goal_digest"]),
        repository_identity=repository_identity,
        idea_id=idea_id,
        mission_id=mission_id,
        mission_version=mission_version,
        world_digest=world_digest,
        mission_digest=mission_digest,
        base_commit=base_commit,
    ).as_dict()
    if dict(delegation) != binding:
        raise DelegationError("brain.delegation.binding_stale")
    return binding


def active_mission_approval(
    graph, *, mission_id: str, mission_version: str, world_digest: str,
    mission_digest: str, base_commit: str, repository_identity: str,
    brain_epoch: int, actor: str,
) -> dict[str, str] | None:
    """Return the current exact approval binding, if one exists."""
    for decision in _grant_decisions(graph, actor=actor, repository_identity=repository_identity):
        candidate = {
            "decision_id": decision.id,
            "answer_id": "",
            "delegated_by": "",
            "goal_id": str(decision.payload.get("goal_id") or ""),
            "goal_digest": str(decision.payload.get("goal_digest") or ""),
            "repository_identity": repository_identity,
            "idea_id": "",
            "mission_id": mission_id,
            "mission_version": mission_version,
            "world_digest": world_digest,
            "mission_digest": mission_digest,
            "base_commit": base_commit,
            "action_class": brain_trust.CLASS_MISSION_APPROVAL,
        }
        answer = _owner_answer(graph, decision, actor=actor)
        mission = graph.get(mission_id)
        idea = resolve_origin_idea(graph, mission) if mission else None
        if answer is not None:
            candidate.update({
                "answer_id": answer.id,
                "delegated_by": str(answer.provenance.get("creator") or ""),
                "idea_id": _covered_idea_id(
                    graph, decision.payload, mission, idea,
                    actor=actor, owner=_answer_owner(answer)),
            })
        try:
            return require_mission_approval(
                graph, delegation=candidate, mission_id=mission_id,
                mission_version=mission_version, world_digest=world_digest,
                mission_digest=mission_digest, base_commit=base_commit,
                repository_identity=repository_identity,
                brain_epoch=brain_epoch, actor=actor)
        except DelegationError:
            continue
    return None


def _grant_decisions(graph, *, actor=None, **payload):
    """Delegation Decisions, filtered before the materialization bound."""
    yield from iter_select(graph, 'Decision', payload={'kind': KIND, **payload},
                            provenance={'creator': actor} if actor is not None else None)


def _grant_head(decision, answer, repository_identity: str) -> dict[str, str]:
    return {
        "decision_id": decision.id,
        "answer_id": answer.id if answer is not None else "",
        "delegated_by": (str(answer.provenance.get("creator") or "")
                         if answer is not None else ""),
        "goal_id": str(decision.payload.get("goal_id") or ""),
        "goal_digest": str(decision.payload.get("goal_digest") or ""),
        "repository_identity": repository_identity,
    }


def _derived_evidence(graph, evidence_id, decision, answer, *, brain_epoch,
                      actor, before_id=None):
    evidence = graph.get(evidence_id) if isinstance(evidence_id, str) else None
    payload = decision.payload
    goal_id = payload["goal_id"]
    if (evidence is None or evidence.type != "Event"
            or evidence.provenance.get("creator") != actor):
        raise DelegationError("brain.delegation.evidence_out_of_scope")
    if evidence.id <= answer.id or (before_id and evidence.id >= before_id):
        raise DelegationError("brain.delegation.contract_invalid")
    kind = evidence.payload.get("kind")
    if (not isinstance(kind, str)
            or kind not in brain_trust.DERIVED_IDEA_EVIDENCE_KINDS
            or (kind == "operator_brain.goal_acceptance"
                and evidence.payload.get("signal") != "failed")):
        raise DelegationError("brain.delegation.evidence_kind_not_derivable")
    if kind != "operator_brain.monitor_episode" and _selected_monitor_goal(graph, payload) is not None:
        raise DelegationError("brain.delegation.monitor_evidence_required")
    evidence_goal = evidence.payload.get("standing_intent_id")
    covered = evidence_goal == goal_id
    if evidence_goal and not covered:
        raise DelegationError("brain.delegation.evidence_out_of_scope")
    if not covered:
        covered = any(
            mission.type == "Mission" and mission.id < evidence.id
            and _mission_covered(graph, payload, mission, goal_id=goal_id,
                                 actor=actor, brain_epoch=brain_epoch,
                                 owner=_answer_owner(answer), before_id=evidence.id)
            for _, mission in graph.neighbors(
                evidence.id, edge_type="derived_from", direction="out"))
    if not covered:
        raise DelegationError("brain.delegation.evidence_out_of_scope")
    if kind == "operator_brain.monitor_episode":
        _require_monitor_episode(graph, evidence, decision, brain_epoch=brain_epoch, before_id=before_id)
    return evidence


def monitor_episode_binding(graph, goal, source_event_id, *, repository_identity, brain_epoch,
                            first_observation_id=None, now=None):
    """Read one trusted failure and its immutable episode identity; grants no execution authority."""
    from .ids import content_digest
    if "front_door" not in _derived_contract(goal).repair_monitors:
        raise DelegationError("brain.delegation.monitor_not_selected")
    from .system_health import trusted_product_reading
    source = trusted_product_reading(graph, source_event_id, project=str(graph.project),
                                    repository_identity=repository_identity, now=now)
    if source is None:
        raise DelegationError("brain.delegation.monitor_source_invalid")
    reading = source.payload["reading"]
    identity = {"workspace": str(graph.scope.workspace), "project": str(graph.project),
                "repository_identity": repository_identity, "condition": reading["condition"],
                "definition": reading["definition"], "target_version": _monitor_target_version(reading)}
    first_id = source.id if first_observation_id is None else first_observation_id
    first = graph.get(first_id) if isinstance(first_id, str) else None
    stamp = approval_binding.parse_time(first.created_at) if first is not None else None
    original = trusted_product_reading(graph, first.id, project=str(graph.project),
        repository_identity=repository_identity, now=stamp.timestamp()) if stamp else None
    if (original is None or first.id > source.id
            or _monitor_target_version(original.payload["reading"]) != identity["target_version"]):
        raise DelegationError("brain.delegation.monitor_anchor_invalid")
    anchor = {"monitor_key": content_digest(identity), "first_observation_id": first.id}
    return {**identity, **anchor, "episode_id": content_digest(anchor), "source_event_id": source.id,
            "source_digest": source.digest, "first_observation_digest": first.digest,
            "standing_intent_id": goal.id, "goal_digest": goal.digest, "brain_epoch": brain_epoch,
            "repo_root": goal.payload["scope"]["repo_root"]}


def _monitor_target_version(reading):
    from .ids import content_digest
    return content_digest({key: reading["target"][key] for key in ("base_url", "commit", "tree", "image_digest")})


def _require_monitor_episode(graph, evidence, decision, *, brain_epoch, before_id):
    when = approval_binding.parse_time(evidence.created_at)
    expected = monitor_episode_binding(graph, graph.require(decision.payload["goal_id"]),
        evidence.payload.get("source_event_id"), repository_identity=decision.payload["repository_identity"],
        brain_epoch=brain_epoch, first_observation_id=evidence.payload.get("first_observation_id"),
        now=when.timestamp() if when else None)
    if decision.payload.get("repair_monitors") != list(_derived_contract(
            graph.require(decision.payload["goal_id"])).repair_monitors):
        raise DelegationError("brain.delegation.monitor_not_authorized")
    if (expected != {key: evidence.payload.get(key) for key in expected}
            or expected["source_event_id"] >= evidence.id
            or not any(node.id == expected["source_event_id"] for _, node in graph.neighbors(
                evidence.id, edge_type="derived_from", direction="out"))):
        raise DelegationError("brain.delegation.monitor_episode_mismatch")
    fresh_monitor_episode_binding(graph, graph.require(decision.payload["goal_id"]), evidence,
        repository_identity=decision.payload["repository_identity"], brain_epoch=brain_epoch, before_id=before_id)


def fresh_monitor_episode_binding(graph, goal, episode, *, repository_identity, brain_epoch, before_id=None):
    """Current failure for an immutable episode; historical effects use their recorded cutoff."""
    from .storage.node_reads import select
    from .system_health import PRODUCT_READING_KIND, PRODUCT_READING_PRODUCER
    latest = select(graph, "Event", payload={"kind": PRODUCT_READING_KIND,
        "repository_identity": repository_identity, "reading.condition": episode.payload["condition"]},
        provenance={"creator": PRODUCT_READING_PRODUCER}, before=before_id, limit=1)
    when = approval_binding.parse_time(graph.require(before_id).created_at) if before_id else None
    binding = monitor_episode_binding(graph, goal, latest[0].id if latest else None,
        repository_identity=repository_identity, brain_epoch=brain_epoch,
        first_observation_id=episode.payload["first_observation_id"], now=when.timestamp() if when else None)
    if binding["episode_id"] != episode.payload["episode_id"]:
        raise DelegationError("brain.delegation.monitor_target_changed")
    return binding


def _derived_contract(goal):
    contract = parse_goal_contract(goal.payload.get("statement"))
    findings = current_use_findings(contract)
    if findings:
        raise DelegationError("brain.delegation.contract_invalid", findings)
    return contract


def _derived_binding(graph, decision, answer, *, evidence_id, text,
                     repository_identity, brain_epoch, actor, consumed,
                     before_id=None):
    evidence = _derived_evidence(
        graph, evidence_id, decision, answer, brain_epoch=brain_epoch,
        actor=actor, before_id=before_id)
    goal = graph.get(decision.payload["goal_id"])
    contract = _derived_contract(goal)
    if consumed >= contract.derived_idea_budget:
        raise DelegationError("brain.delegation.derived_budget_exhausted")
    reason = brain_trust.derived_idea_text_reason(
        text, evidence.id, contract.derivation_paths)
    if reason:
        raise DelegationError("brain.delegation." + reason)
    return DerivedIdeaGrantBinding(
        **_grant_head(decision, answer, repository_identity),
        evidence_id=evidence.id, evidence_digest=evidence.digest,
        evidence_kind=evidence.payload["kind"],
        text_digest=hashlib.sha256(text.encode()).hexdigest(),
        budget_limit=contract.derived_idea_budget, derived_consumed=consumed,
    ).as_dict()


def _result_idea_id(event):
    result = event.payload.get("result")
    idea_id = result.get("idea_id") if isinstance(result, Mapping) else None
    return idea_id if isinstance(idea_id, str) else None


def _derived_idea_id(graph, event):
    idea_id = _result_idea_id(event)
    idea = graph.get(idea_id) if idea_id is not None else None
    return idea.id if idea is not None and idea.type == "Idea" else None


def _audit_derived(graph, event, *, consumed, brain_epoch, actor, owner_actors=None):
    payload = event.payload
    binding, target = payload.get("goal_delegation"), payload.get("target")
    if (event.type != "Event" or event.provenance.get("creator") != actor
            or payload.get("kind") != brain_trust.ACTION_EVENT_KIND
            or payload.get("action") != "submit_idea"
            or payload.get("status") != "success"
            or payload.get("authorization_mode") != AUTHORIZATION_MODE
            or not isinstance(binding, Mapping) or not isinstance(target, Mapping)):
        return False
    try:
        decision, _, goal_id, answer = _require_grant(
            graph, binding, action_class=brain_trust.CLASS_DERIVED_IDEA,
            repository_identity=payload.get("repository_identity"),
            brain_epoch=brain_epoch, actor=actor, before_id=event.id)
        if (goal_id != payload.get("standing_intent_id")
                or (owner_actors is not None
                    and answer.provenance.get("creator") not in owner_actors)):
            return False
        expected = _derived_binding(
            graph, decision, answer, evidence_id=target.get("evidence_id"),
            text=target.get("text"), repository_identity=payload.get("repository_identity"),
            brain_epoch=brain_epoch, actor=actor, consumed=consumed, before_id=event.id)
    except DelegationError:
        return False
    idea = graph.get(_derived_idea_id(graph, event) or "")
    return bool(dict(binding) == expected and idea is not None
                and answer.id < idea.id < event.id
                and idea.provenance.get("creator") == actor
                and idea.payload.get("text") == target.get("text"))


def _audited_ordinary_submission(graph, event, *, brain_epoch, actor):
    payload = event.payload
    target = payload.get('target')
    if (payload.get('action_class') != brain_trust.CLASS_SUBMIT_IDEA
            or not isinstance(target, Mapping)
            or brain_trust.classify_action({'action': 'submit_idea', 'target': target}).action_class
            != brain_trust.CLASS_SUBMIT_IDEA):
        return False
    binding = payload.get('goal_delegation')
    if payload.get('authorization_mode') == AUTHORIZATION_MODE:
        return (isinstance(binding, Mapping)
            and set(binding) == set(SubmitIdeaGrantBinding.__dataclass_fields__)
            and audit_delegated_effect(graph, event, brain_epoch=brain_epoch, actor=actor))
    if payload.get('authorization_mode') != 'ask_first' or binding:
        return False
    decision = graph.get(str(payload.get('authorization_id') or ''))
    answer = _owner_answer(graph, decision, actor=actor) if decision is not None else None
    return bool(answer and brain_trust.action_has_valid_authorization(
        graph, event, owner_actors={answer.provenance['creator']}))


def _derivation_history(graph, goal_id, *, brain_epoch, actor, before_id=None):
    """Replay in effect order, counting only successes that pass their audit.

    The counter belongs to the Goal, not the grant. A later grant or effect
    cannot reset it or change the validity of an earlier creation.
    """
    events = list(iter_select(graph, 'Event', payload={'kind': brain_trust.ACTION_EVENT_KIND,
        'action': 'submit_idea', 'standing_intent_id': goal_id}, before=before_id,
        newest_first=False))
    valid = []
    unaccounted = []
    for event in events:
        if _audit_derived(graph, event, consumed=len(valid),
                          brain_epoch=brain_epoch, actor=actor):
            valid.append(event)
        elif (event.provenance.get('creator') == actor and event.payload.get('status') == 'success'
              and not _audited_ordinary_submission(graph, event, brain_epoch=brain_epoch, actor=actor)):
            unaccounted.append(event.id)
    return valid, unaccounted


def _audited_derivations(graph, goal_id, *, brain_epoch, actor, before_id=None):
    return _derivation_history(graph, goal_id, brain_epoch=brain_epoch,
                              actor=actor, before_id=before_id)[0]


def _derived_consumed(graph, goal_id, *, brain_epoch, actor):
    valid, unaccounted = _derivation_history(graph, goal_id, brain_epoch=brain_epoch, actor=actor)
    if unaccounted:
        raise DelegationError('brain.delegation.derived_history_unaccounted', unaccounted)
    return len(valid)


def goal_cohort_targets(brain, goal):
    """Keep audited derived work inside its Goal without granting a new effect.

    Creation authority is historical. Planning still rechecks the current
    grant, exact Idea revision and Goal at its ordinary dispatch boundary.
    Tags and target-added Events cannot substitute for the creation audit.
    """
    from . import brain_autopilot
    from .brain import BRAIN_EPOCH
    from .storage.project_graph import nodes_by_id
    targets = brain_autopilot.cohort_targets(
        brain, goal, brain_autopilot.named_goal_target_nodes(brain, goal))
    # One batched read for every derived Idea, not two fetches of each.
    wanted = [_result_idea_id(event) for event in _audited_derivations(
        brain.graph, goal.id, brain_epoch=BRAIN_EPOCH, actor=brain.operator_actor)]
    known = nodes_by_id(brain.graph, [idea_id for idea_id in wanted if idea_id is not None])
    for idea_id in wanted:
        idea = known.get(idea_id) if idea_id is not None else None
        if idea is not None and idea.type == "Idea" and brain._node_in_repository(idea):
            targets.append(idea)
    return targets


def assignment_cohort(brain, goal):
    targets = goal_cohort_targets(brain, goal)
    return list(dict.fromkeys([*brain._named_goal_target_ids(goal), *(node.id for node in targets)])), targets


def require_derived_idea(
    graph, *, delegation, evidence_id, text, contract, repository_identity,
    brain_epoch, actor,
):
    """Validate explicit owner authority against the recorded Goal contract."""
    decision, _, goal_id, answer = _require_grant(
        graph, delegation, action_class=brain_trust.CLASS_DERIVED_IDEA,
        repository_identity=repository_identity, brain_epoch=brain_epoch, actor=actor)
    recorded = parse_goal_contract(graph.get(goal_id).payload.get("statement"))
    if contract != recorded:
        raise DelegationError("brain.delegation.contract_invalid")
    binding = _derived_binding(
        graph, decision, answer, evidence_id=evidence_id, text=text,
        repository_identity=repository_identity, brain_epoch=brain_epoch, actor=actor,
        consumed=_derived_consumed(graph, goal_id, brain_epoch=brain_epoch, actor=actor))
    if dict(delegation) != binding:
        raise DelegationError("brain.delegation.binding_stale")
    return binding


def active_derived_idea_grant(
    graph, *, evidence_id, text, contract, repository_identity, brain_epoch, actor,
):
    """Return a currently valid binding without granting missing classes."""
    for decision in _grant_decisions(graph, actor=actor, repository_identity=repository_identity):
        try:
            _, _, goal_id, answer = _require_grant(
                graph, {"decision_id": decision.id},
                action_class=brain_trust.CLASS_DERIVED_IDEA,
                repository_identity=repository_identity, brain_epoch=brain_epoch, actor=actor)
            candidate = _derived_binding(
                graph, decision, answer, evidence_id=evidence_id, text=text,
                repository_identity=repository_identity, brain_epoch=brain_epoch,
                actor=actor, consumed=_derived_consumed(graph, goal_id, brain_epoch=brain_epoch, actor=actor))
            return require_derived_idea(
                graph, delegation=candidate, evidence_id=evidence_id, text=text,
                contract=contract, repository_identity=repository_identity,
                brain_epoch=brain_epoch, actor=actor)
        except DelegationError:
            continue
    return None


def _planning_ideas(graph, payload, idea, *, actor, owner, before_id=None):
    family = _idea_family_ids(graph, idea)
    named = _granted_ideas(graph, payload, family, actor=actor, owner=owner,
                           before_id=before_id)
    if named:
        return named, payload.get("scope_kind", SCOPE_EXACT) == SCOPE_EXACT
    derived = {_derived_idea_id(graph, event) for event in _audited_derivations(
        graph, payload.get("goal_id"), brain_epoch=payload.get("brain_epoch"),
        actor=actor, before_id=before_id)}
    return family & derived, True


def _goal_evidence(graph, *, goal, evidence_id, brain_epoch, actor):
    """Resolve evidence through the existing post-grant scope validator."""
    for decision in _grant_decisions(graph, actor=actor, goal_id=goal.id):
        try:
            _, _, _, answer = _require_grant(
                graph, {"decision_id": decision.id},
                action_class=brain_trust.CLASS_DERIVED_IDEA,
                repository_identity=decision.payload.get("repository_identity"),
                brain_epoch=brain_epoch, actor=actor, live_settings=False)
            return _derived_evidence(
                graph, evidence_id, decision, answer,
                brain_epoch=brain_epoch, actor=actor)
        except DelegationError:
            continue
    return None


def derived_idea_context(graph, *, goal, contract, evidence_id, text,
                         brain_epoch, actor):
    """Trust facts come from the active contract and validated graph evidence."""
    if (goal is None or current_use_findings(contract)
            or contract != parse_goal_contract(goal.payload.get("statement"))):
        return {}
    evidence = _goal_evidence(
        graph, goal=goal, evidence_id=evidence_id, brain_epoch=brain_epoch, actor=actor)
    if evidence is None:
        return {}
    try:
        consumed = _derived_consumed(graph, goal.id, brain_epoch=brain_epoch, actor=actor)
    except DelegationError:
        return {}
    return {
        "evidence_id": evidence.id, "evidence_kind": evidence.payload["kind"],
        "evidence_goal_id": goal.id, "goal_id": goal.id,
        "derived_budget_remaining": max(0, contract.derived_idea_budget - consumed),
        "derivation_paths": contract.derivation_paths,
    }


def proposal_derived_context(brain, proposal):
    from .brain import BRAIN_EPOCH
    if proposal.get("action") != "submit_idea" or not (proposal.get("target") or {}).get("evidence_id"):
        return {}
    goal = brain._active_intent_node()
    if goal is None:
        return {}
    target = proposal.get("target") or {}
    return derived_idea_context(
        brain.graph, goal=goal, contract=parse_goal_contract(goal.payload["statement"]),
        evidence_id=target.get("evidence_id"), text=target.get("text"),
        brain_epoch=BRAIN_EPOCH, actor=brain.actor)


def _cited_derivations(graph, goal, audited):
    """Include queued receipts after an interrupted action, without spending budget."""
    cited = {event.payload["target"]["evidence_id"]: _derived_idea_id(graph, event)
             for event in audited}
    for idea in iter_select(graph, 'Idea', tags=(goal.id, 'brain-derived'),
                             newest_first=False):
        for evidence_id in brain_trust._idea_section(idea.payload.get("text"), "## Evidence"):
            cited.setdefault(evidence_id, idea.id)
    return cited


def derived_idea_board(graph, *, goal, brain_epoch, actor):
    """Bounded, deterministic evidence projection; sensing never writes."""
    contract = parse_goal_contract(goal.payload.get("statement"))
    audited, unaccounted = _derivation_history(graph, goal.id, brain_epoch=brain_epoch, actor=actor)
    budget = {"limit": contract.derived_idea_budget, "consumed": len(audited),
              "remaining": 0 if unaccounted else max(0, contract.derived_idea_budget - len(audited)),
              **({'unaccounted_actions': unaccounted} if unaccounted else {})}
    cited = _cited_derivations(graph, goal, audited)
    entries = []
    evidence_nodes = list(iter_select(graph, 'Event', provenance={'creator': actor},
        kinds=sorted(brain_trust.DERIVED_IDEA_EVIDENCE_KINDS), newest_first=False))
    for node in evidence_nodes:
        if node.id in cited or current_use_findings(contract) or unaccounted or not contract.derivation_paths:
            continue
        evidence = _goal_evidence(
            graph, goal=goal, evidence_id=node.id, brain_epoch=brain_epoch, actor=actor)
        if evidence is None:
            continue
        payload = evidence.payload
        mission_ids = sorted(node.id for _, node in graph.neighbors(
            evidence.id, edge_type="derived_from", direction="out") if node.type == "Mission")
        entries.append({
            "id": evidence.id, "kind": payload["kind"],
            "mission_id": payload.get("mission_id") or next(iter(mission_ids), None),
            "summary": str(payload.get("summary") or payload.get("report")
                           or payload.get("observation") or payload.get("signal")
                           or payload["kind"])[:400],
        })
        if len(entries) == 10:
            break
    return {"derivable_evidence": entries, "derived_budget": budget}


def submission_outside_goal(brain, goal, proposal):
    from .brain_autopilot import pinned_scope
    target = proposal.get("target") or {}
    contract = parse_goal_contract(goal.payload.get("statement"))
    derived = (proposal.get("action") == "submit_idea" and target.get("evidence_id")
               and not current_use_findings(contract) and contract.derived_idea_budget > 0)
    return pinned_scope(brain, goal) and not derived


def derived_proposal_duplicate(brain, goal, proposal):
    from .brain import BRAIN_EPOCH
    if (proposal.get("action") != "submit_idea" or goal is None
            or not (proposal.get("target") or {}).get("evidence_id")):
        return None
    audited = _audited_derivations(
        brain.graph, goal.id, brain_epoch=BRAIN_EPOCH, actor=brain.actor)
    idea_id = _cited_derivations(brain.graph, goal, audited).get(
        (proposal.get("target") or {}).get("evidence_id"))
    if idea_id:
        return {"status": "duplicate", "action": "submit_idea", "effect": False,
                "result": {"id": idea_id, "idea_id": idea_id},
                "report": "This evidence already has a derived Idea."}
    return None


def submit_idea(brain, target, delegation):
    from .brain import BRAIN_EPOCH
    if not target.get("evidence_id"):
        goal = brain._active_intent_node()
        if goal is not None and parse_goal_contract(goal.payload.get("statement")).repair_monitors:
            raise DelegationError("brain.delegation.monitor_evidence_required")
        return brain.service.new_idea(
            idea_text=target["text"], repo_root=brain.repo_root,
            engine=target["engine"], actor=brain.actor)
    goal = brain._active_intent_node()
    if goal is None:
        raise DelegationError("brain.delegation.goal_inactive")
    require_derived_idea(
        brain.graph, delegation=delegation, evidence_id=target["evidence_id"],
        text=target["text"], contract=parse_goal_contract(goal.payload["statement"]),
        repository_identity=brain._repository_identity(),
        brain_epoch=BRAIN_EPOCH, actor=brain.actor)
    if derived_proposal_duplicate(brain, goal, {"action": "submit_idea", "target": target}):
        raise DelegationError("brain.delegation.evidence_already_cited")
    result = brain.service.queue_idea(
        target["text"], brain.repo_root, brain.actor, tags=["brain-derived", goal.id])
    return {**result, "idea_id": result["id"]}


def record_created_targets(brain, action, result, source, event):
    goal_id = brain._source_goal_id(source)
    if not goal_id or action not in {"submit_idea", "plan_queued", "queue_gate_repair"}:
        return
    try:
        for key in ("mission_id", "conversation_id", "idea_id", "id"):
            candidate = result.get(key) if isinstance(result, dict) else None
            if isinstance(candidate, str):
                brain._record_goal_target(goal_id, candidate, reason=f"created_by_{action}")
    except Exception as scope_exc:
        # Binding failure must never falsify an already completed effect.
        brain._event("operator_brain.goal_target_failed", {
            "repo_root": brain.repo_root, "standing_intent_id": goal_id,
            "action_event_id": event.id, "status": "failure",
            "report": "The completed action could not be bound to its goal.",
            "error": str(scope_exc)[:500],
        }, event.id)


def derived_budget_stop(brain):
    """Ask once per Goal revision/evidence pair, before proposing more work."""
    from .brain import BRAIN_EPOCH
    if brain.role != "operator" or brain._active_intent_node() is None:
        return None
    with brain._authority_lock:
        goal = brain._active_intent_node()
        if goal is None or brain._authority_refusal(goal.id) is not None:
            return None
        board = derived_idea_board(
            brain.graph, goal=goal, brain_epoch=BRAIN_EPOCH, actor=brain.actor)
        budget, evidence = board["derived_budget"], board["derivable_evidence"]
        if budget["remaining"] or not evidence:
            return None
        evidence_id = evidence[0]["id"]
        facts = {"goal_digest": goal.digest, "evidence_id": evidence_id}
        prior = brain.graph.events_with_kind_prefix(
            kind_prefix="operator_brain.derived_budget_exhausted", payload_equals=facts,
            creator=brain.actor, limit=1)
        if prior:
            return {"status": "awaiting_human", "event_id": prior[0].id,
                    "effect": False, "report": prior[0].payload["report"]}
        report = (f"Evidence {evidence_id} can produce a derived Idea, but the Goal's "
                  f"derived-Idea budget is exhausted (limit {budget['limit']}, "
                  f"consumed {budget['consumed']}, remaining 0). "
                  "Brian must revise the Goal budget to continue. Safe default: stay idle.")
        proposal = {"action": "report_only", "target": {"message": report},
                    "rationale": report, "ask_first": True}
        _, trust = brain._trust_provenance(proposal)
        event = brain._event("operator_brain.derived_budget_exhausted", {
            **facts, **trust, "authorization_mode": "ask_first", "ask_first": True,
            "standing_intent_id": goal.id, "repo_root": brain.repo_root,
            "derived_budget": budget, "report": report,
        }, evidence_id)
        return brain._escalate(proposal, event, extra_decision_fields={
            **facts, "derived_budget": budget})


def _unchanged_idea(graph, idea, named):
    return any((node := graph.get(named_id)) is not None
               and node.payload.get("text") == idea.payload.get("text")
               for named_id in named)


def require_submit_idea(
    graph, *, delegation, text, engine, repository_identity, brain_epoch, actor,
):
    decision, payload, _, answer = _require_grant(
        graph, delegation, action_class=brain_trust.CLASS_SUBMIT_IDEA,
        repository_identity=repository_identity, brain_epoch=brain_epoch, actor=actor)
    if payload.get("scope_kind") != SCOPE_GOAL_BOUND:
        raise DelegationError("brain.delegation.idea_out_of_scope")
    if parse_goal_contract(graph.require(payload["goal_id"]).payload.get("statement")).repair_monitors:
        raise DelegationError("brain.delegation.monitor_evidence_required")
    if not isinstance(text, str) or not text.strip():
        raise DelegationError("brain.delegation.text_required")
    if brain_trust.named_enforcement_paths({"text": text}):
        raise DelegationError("brain.delegation.enforcement_path")
    if not isinstance(engine, str) or not engine.strip():
        raise DelegationError("brain.delegation.engine_required")
    binding = SubmitIdeaGrantBinding(
        **_grant_head(decision, answer, repository_identity),
        text_digest=hashlib.sha256(text.encode()).hexdigest(), engine=engine,
    ).as_dict()
    if dict(delegation) != binding:
        raise DelegationError("brain.delegation.binding_stale")
    return binding


def active_submit_idea_grant(
    graph, *, text, engine, repository_identity, brain_epoch, actor,
):
    for decision in _grant_decisions(graph, actor=actor, repository_identity=repository_identity):
        answer = _owner_answer(graph, decision, actor=actor)
        candidate = SubmitIdeaGrantBinding(
            **_grant_head(decision, answer, repository_identity),
            text_digest=hashlib.sha256(str(text).encode()).hexdigest(), engine=engine,
        ).as_dict()
        try:
            return require_submit_idea(
                graph, delegation=candidate, text=text, engine=engine,
                repository_identity=repository_identity, brain_epoch=brain_epoch, actor=actor)
        except DelegationError:
            continue
    return None


def require_plan_queued(
    graph, *, delegation: Mapping[str, object] | None, idea_id: str,
    engine: str, idea_in_repository: bool, repository_identity: str,
    brain_epoch: int, actor: str, execution_engine: str | None = None, review_engine: str | None = None,
) -> dict[str, object]:
    """Rebuild and validate one delegated ``plan_queued`` from graph facts.

    Only an Idea the owner named in the Goal (by supersession family, with
    the named text unchanged), still queued, in this repository, with every
    declared dependency delivered, and declaring no enforcement path, is
    planned without a card. Enforcement paths are really refused later at
    the produced Mission's approval and retry; Ideas rarely declare
    writable paths. The binding pins the Idea revision's digest.
    """
    decision, payload, goal_id, answer = _require_grant(
        graph, delegation, action_class=brain_trust.CLASS_PLAN_QUEUED,
        repository_identity=repository_identity, brain_epoch=brain_epoch,
        actor=actor)
    idea = graph.get(str(idea_id or ""))
    if idea is None or idea.type != "Idea":
        raise DelegationError("brain.delegation.idea_missing", idea_id)
    if idea.payload.get("status") != "queued":
        raise DelegationError("brain.delegation.idea_not_queued", idea_id)
    if idea_in_repository is not True:
        raise DelegationError("brain.delegation.idea_outside_repository", idea_id)
    if any(linked.type == "Idea" for _, linked in graph.neighbors(
            idea.id, edge_type="supersedes", direction="in")):
        raise DelegationError("brain.delegation.idea_superseded", idea_id)
    if brain_trust.named_enforcement_paths(idea.payload) and not protected_paths_granted(payload):
        # An Idea whose own text or declared paths reach the enforcement
        # floor is never planned without a card, under any grant.
        raise DelegationError("brain.delegation.enforcement_path")
    named, unchanged_required = _planning_ideas(
        graph, payload, idea, actor=actor,
        owner=_answer_owner(answer))
    if not named:
        raise DelegationError("brain.delegation.idea_out_of_scope")
    # Exact scope: lifecycle copies keep the owner's text verbatim; an
    # editor revision carries text the owner never delegated, so it asks
    # like any other. A repository grant names no text; the head's digest
    # (pinned below) is the revision the Brain saw.
    if unchanged_required and not _unchanged_idea(graph, idea, named):
        raise DelegationError("brain.delegation.idea_text_changed", idea_id)
    unmet = unmet_dependencies(graph, idea)
    if unmet:
        raise DelegationError("brain.delegation.dependency_unmet", unmet)
    if not isinstance(engine, str) or not engine:
        raise DelegationError("brain.delegation.engine_required")
    binding = PlanGrantBinding(
        **_grant_head(decision, answer, repository_identity),
        idea_id=idea.id, idea_digest=str(idea.digest), engine=engine,
    ).as_dict()
    from .brain_planning import phase_values
    binding.update(phase_values({'execution_engine': execution_engine, 'review_engine': review_engine}))
    if dict(delegation) != binding:
        raise DelegationError("brain.delegation.binding_stale")
    return binding


def open_question_batch(graph, conversation) -> str | None:
    """The planner's unanswered question batch on a current Conversation
    head, or None when there is nothing to answer."""
    if (conversation is None or conversation.type != "Conversation"
            or conversation.payload.get("status") == "failed"):
        return None
    interview = conversation.payload.get("planning_interview")
    if not isinstance(interview, Mapping):
        return None
    batch = str(interview.get("question_batch") or "")
    if (not batch or interview.get("owner_answer")
            or any(linked.type == "Conversation"
                   for _, linked in graph.neighbors(
                       conversation.id, edge_type="supersedes",
                       direction="in"))):
        return None
    return batch


def planning_round(conversation) -> int:
    """Which interview round a Conversation head carries; 1 when unmarked.
    The planner opens a new round each time the model asks again after an
    answer, so this is how many answers the family has already used."""
    interview = (conversation.payload.get("planning_interview")
                 if conversation is not None else None)
    try:
        return int((interview or {}).get("round") or 1)
    except (TypeError, ValueError):
        return 1


def answerable_conversation(graph, conversation) -> tuple:
    """(batch, idea) when the planner is waiting on an answer for an Idea
    that is still being planned; (None, None) otherwise. A retired or
    re-queued Idea, or a failed conversation, is nobody's question."""
    batch = open_question_batch(graph, conversation)
    idea = resolve_conversation_idea(graph, conversation) if batch else None
    if idea is None or idea.type != "Idea":
        return None, None
    head = graph.head_of(idea.id)
    if head is None or head.payload.get("status") != "planning":
        return None, None
    return batch, idea


def corrective_evidence(graph, mission_id, *, run_id=None, before_id=None):
    """Read the rejecting binding review and its recorded candidate in full."""
    from .bundles import is_binding_review
    runs = [node for _, node in graph.neighbors(
        mission_id, edge_type="executed_as", direction="out")
        if node.type == "Run" and (run_id is None or node.id == run_id)]
    run = max(runs, key=lambda node: node.id, default=None)
    if run is None:
        return None
    reviews = [node for _, node in graph.neighbors(run.id, edge_type="reviewed_by", direction="out")
               if node.type == "Review" and is_binding_review(node.payload)
               and (before_id is None or node.id < before_id)]
    review = max(reviews, key=lambda node: node.id, default=None)
    if review is None or review.payload.get("approve") is not False:
        return None
    candidates = [node for _, node in graph.neighbors(run.id, edge_type="produced", direction="out")
                  if node.type == "Evidence" and node.payload.get("head_commit")
                  and (before_id is None or node.id < before_id)]
    candidate = max(candidates, key=lambda node: node.id, default=None)
    return {"run": run, "review": review, "candidate": candidate}


#: Corrective replies the Brain may send on its own to waiting specs of one
#: Idea family. Each reply yields a new spec, so a per-Mission limit alone
#: would not stop a loop.
SPEC_READY_CORRECTIONS = 4
#: A spec waiting for approval, or one whose launch failed with no run
#: (2026-11-04: the trial's Follow-up 1 was RECOVERY_REQUIRED after a launch
#: bug when the Brain found a real plan error to correct).
_WAITING_CORRECTION_STATES = ("SPEC_READY", "RECOVERY_REQUIRED")


def _corrective_binding(graph, decision, answer, *, mission_id, conversation_id,
                        message_digest, repository_identity, brain_epoch, actor,
                        before_id=None, run_id=None, failure_id=None, mission_state=None):
    from .intent_trace import resolve_planning_conversation
    mission, conversation = graph.get(mission_id), graph.get(conversation_id)
    if mission is None or mission.type != "Mission" or conversation is None or conversation.type != "Conversation":
        raise DelegationError("brain.delegation.corrective_target_missing")
    if (brain_trust.enforcement_path_matches(_writable_paths(mission))
            and not protected_paths_granted(decision.payload)):
        raise DelegationError("brain.delegation.enforcement_path")
    if before_id is None:
        rows = graph.mission_rows(mission_id=mission.id, limit=1)
        head = resolve_planning_conversation(graph, mission)
        mission_state = rows[0]["state"] if rows else None
        allowed = ("FAILED", *_WAITING_CORRECTION_STATES,
                   *(("DRAFT_READY",) if autonomous_grant(decision.payload) else ()))
        if mission_state not in allowed or head is None or head.id != conversation.id:
            raise DelegationError("brain.delegation.corrective_target_changed")
        run_id = rows[0].get("run_id")
    if not _mission_covered(graph, decision.payload, mission, goal_id=decision.payload["goal_id"],
                            actor=actor, brain_epoch=brain_epoch, owner=_answer_owner(answer), before_id=before_id):
        raise DelegationError("brain.delegation.mission_out_of_scope")
    if mission_state in _WAITING_CORRECTION_STATES or _autonomous_correction(
            graph, decision, mission, mission_state, run_id=run_id, before_id=before_id):
        return _spec_ready_correction(graph, decision, answer, mission, conversation,
            message_digest=message_digest, repository_identity=repository_identity,
            actor=actor, before_id=before_id, mission_state=mission_state)
    failure = (graph.get(failure_id) if before_id else next(iter(iter_select(
        graph, "Event", payload={"kind": "workflow.transition", "mission": mission.id})), None))
    if (failure is None or failure.payload.get("state") != "FAILED"
            or failure.payload.get("mission") != mission.id
            or (before_id and failure.id >= before_id)):
        raise DelegationError("brain.delegation.corrective_failure_missing")
    facts = corrective_evidence(graph, mission.id, run_id=run_id, before_id=before_id)
    if facts is None or facts["candidate"] is None:
        raise DelegationError("brain.delegation.candidate_not_retained")
    prior = iter_select(graph, "Event", payload={"kind": "operator_brain.action",
        "action_class": brain_trust.CLASS_CORRECTIVE_REPLY, "mission_id": mission.id,
        "status": "success"}, provenance={"creator": actor}, before=before_id)
    if any(True for _ in prior):
        raise DelegationError("brain.delegation.corrective_reply_consumed")
    return {**_grant_head(decision, answer, repository_identity),
        "action_class": brain_trust.CLASS_CORRECTIVE_REPLY,
        "mission_id": mission.id, "mission_digest": mission.digest, "mission_state": "FAILED", "failure_id": failure.id,
        "conversation_id": conversation.id, "conversation_digest": conversation.digest,
        "run_id": facts["run"].id, "review_id": facts["review"].id,
        "review_digest": facts["review"].digest,
        "candidate_id": facts["candidate"].id, "candidate_digest": facts["candidate"].digest,
        "candidate_head": facts["candidate"].payload["head_commit"], "message_digest": message_digest}


def _autonomous_correction(graph, decision, mission, state, *, run_id, before_id=None) -> bool:
    """Whether an autonomous grant corrects this Build inside the Idea family
    budget: a draft its merge gate blocked, or a failed Build that no binding
    review rejected (a failed check or run). A review rejection keeps its own
    once-per-Build rule (2026-11-05)."""
    if state not in ("DRAFT_READY", "FAILED") or not autonomous_grant(decision.payload):
        return False
    if state == "FAILED" and corrective_evidence(
            graph, mission.id, run_id=run_id, before_id=before_id) is not None:
        return False
    _require_autonomous(decision, before_id=before_id)
    return True


def _spec_ready_correction(graph, decision, answer, mission, conversation, *, message_digest,
                           repository_identity, actor, before_id=None, mission_state="SPEC_READY"):
    """A Goal-covered waiting spec the Brain may send back to its planner, or
    under an autonomous grant a gate-blocked or failed Build.

    Owner direction 2026-11-03 ("give the Brain more freedom to fix things
    without blocking or asking"): a spec in the goal may be corrected without
    an owner card, up to SPEC_READY_CORRECTIONS times per Idea family. The
    revised spec still passes readiness, guarded review and the merge gate.
    """
    family = _idea_family_ids(graph, resolve_origin_idea(graph, mission))
    used = 0
    for event in iter_select(graph, "Event", payload={"kind": "operator_brain.action",
            "action_class": brain_trust.CLASS_CORRECTIVE_REPLY, "status": "success"},
            provenance={"creator": actor}, before=before_id):
        prior = graph.get(str(event.payload.get("mission_id") or ""))
        if prior is None or prior.type != "Mission":
            continue
        origin = resolve_origin_idea(graph, prior)
        # Without a resolvable origin the Mission itself is the family.
        used += prior.id == mission.id or (origin is not None and origin.id in family)
    if used >= SPEC_READY_CORRECTIONS:
        raise DelegationError("brain.delegation.corrective_reply_consumed")
    return {**_grant_head(decision, answer, repository_identity),
        "action_class": brain_trust.CLASS_CORRECTIVE_REPLY,
        "mission_id": mission.id, "mission_digest": mission.digest, "mission_state": mission_state,
        "conversation_id": conversation.id, "conversation_digest": conversation.digest,
        "message_digest": message_digest}


def require_corrective_reply(graph, *, delegation, conversation_id, repository_identity,
                             brain_epoch, actor, message=None):
    """Rebuild one Goal-authorized correction at the effect boundary."""
    decision, _, _, answer = _require_grant(graph, delegation,
        action_class=brain_trust.CLASS_CORRECTIVE_REPLY, repository_identity=repository_identity,
        brain_epoch=brain_epoch, actor=actor)
    digest = (hashlib.sha256(message.strip().encode()).hexdigest() if message is not None
              else delegation.get("message_digest"))
    binding = _corrective_binding(graph, decision, answer,
        mission_id=delegation.get("mission_id"), conversation_id=conversation_id,
        message_digest=digest, repository_identity=repository_identity, brain_epoch=brain_epoch, actor=actor)
    if binding != delegation:
        raise DelegationError("brain.delegation.binding_stale")
    return binding


def active_corrective_reply(graph, *, mission_id, conversation_id, message,
                            repository_identity, brain_epoch, actor):
    if not str(message or "").strip():
        return None
    for decision in _grant_decisions(graph, actor=actor, repository_identity=repository_identity):
        answer = _owner_answer(graph, decision, actor=actor)
        try:
            binding = _corrective_binding(graph, decision, answer, mission_id=mission_id,
                conversation_id=conversation_id, message_digest=hashlib.sha256(message.strip().encode()).hexdigest(),
                repository_identity=repository_identity, brain_epoch=brain_epoch, actor=actor)
            return require_corrective_reply(graph, delegation=binding, conversation_id=conversation_id,
                message=message, repository_identity=repository_identity, brain_epoch=brain_epoch, actor=actor)
        except DelegationError:
            continue
    return None


def _audit_corrective_reply(graph, event, binding, target, decision, answer, *, brain_epoch, actor):
    try:
        rebuilt = _corrective_binding(graph, decision, answer, mission_id=event.payload.get("mission_id"),
            conversation_id=target.get("conversation_id"),
            message_digest=hashlib.sha256(str(target.get("message") or "").strip().encode()).hexdigest(),
            repository_identity=binding["repository_identity"], brain_epoch=brain_epoch, actor=actor,
            before_id=event.id, run_id=binding.get("run_id"), failure_id=binding.get("failure_id"),
            mission_state=binding.get("mission_state"))
        return rebuilt == binding
    except DelegationError:
        return False


#: A Build the grant may cancel: none is running, so no work is cut short.
CANCEL_STATES = ("SPEC_READY", "APPROVED", "FAILED", "RECOVERY_REQUIRED",
                 "RECOMPOSE_BLOCKED", "DRAFT_READY")
_DELIVERED_STATES = ("MERGED", "ALREADY_SATISFIED")
_DEAD_STATES = ("CANCELLED", "FAILED")


def cancel_evidence_ids(target) -> list[str]:
    """The Builds a cancel names as its replacement: the successor first,
    then each graph id its reason note cites, in order."""
    target = target if isinstance(target, Mapping) else {}
    reason = target.get("reason") if isinstance(target.get("reason"), Mapping) else {}
    ids = [str(target.get("superseded_by") or ""),
           *_GRAPH_ID_RE.findall(str(reason.get("note") or ""))]
    return list(dict.fromkeys(value.upper() for value in ids if value))


def _cancel_bases(graph, mission, evidence, successor, *, before_id=None) -> set[str]:
    """Why ``evidence`` replaces ``mission``: "delivered" (it merged or was
    already satisfied) and "successor" (the cancel names it, it is newer,
    and it is still alive). Replay checks only the recorded facts."""
    bases = set()
    if any(event.payload.get("state") in _DELIVERED_STATES for event in iter_select(
            graph, "Event", payload={"kind": "workflow.transition", "mission": evidence.id},
            before=before_id)):
        bases.add("delivered")
    if evidence.id == successor and evidence.id > mission.id:
        rows = [] if before_id else graph.mission_rows(mission_id=evidence.id, limit=1)
        if before_id or (rows and rows[0]["state"] not in _DEAD_STATES):
            bases.add("successor")
    return bases


def _work_root_id(graph, mission) -> str | None:
    """A Build's Work: its recorded work binding, else the oldest Idea in the
    supersession family of the Idea it was planned from. Follow-up Ideas are
    other Work."""
    from .intent_trace import resolve_bound_work_root
    root = resolve_bound_work_root(graph, mission)
    if root is not None:
        return root.id
    family = _idea_family_ids(graph, resolve_origin_idea(graph, mission))
    return min(family) if family else None


def _cancel_binding(graph, decision, answer, *, mission_id, successor, candidates,
                    repository_identity, brain_epoch, actor, before_id=None, basis=None):
    mission = graph.get(str(mission_id or ""))
    if mission is None or mission.type != "Mission":
        raise DelegationError("brain.delegation.cancel_target_missing")
    if decision.payload.get("scope_kind") not in REPOSITORY_SCOPES:
        raise DelegationError("brain.delegation.contract_invalid")
    if (brain_trust.enforcement_path_matches(_writable_paths(mission))
            and not protected_paths_granted(decision.payload)):
        raise DelegationError("brain.delegation.enforcement_path")
    if before_id is None:
        rows = graph.mission_rows(mission_id=mission.id, limit=1)
        if not rows or rows[0]["state"] not in CANCEL_STATES:
            raise DelegationError("brain.delegation.cancel_target_changed")
    if not _mission_covered(graph, decision.payload, mission, goal_id=decision.payload["goal_id"],
                            actor=actor, brain_epoch=brain_epoch, owner=_answer_owner(answer),
                            before_id=before_id):
        raise DelegationError("brain.delegation.mission_out_of_scope")
    work = _work_root_id(graph, mission)
    for evidence_id in candidates:
        evidence = graph.get(str(evidence_id or ""))
        if (work is None or evidence is None or evidence.type != "Mission"
                or evidence.id == mission.id or (before_id and evidence.id >= before_id)
                or _work_root_id(graph, evidence) != work):
            continue
        bases = _cancel_bases(graph, mission, evidence, successor, before_id=before_id)
        found = (basis if basis in bases else None) if basis else (
            "delivered" if "delivered" in bases else next(iter(bases), None))
        if found is None:
            continue
        return {**_grant_head(decision, answer, repository_identity),
            "action_class": brain_trust.CLASS_CANCEL_SUPERSEDE,
            "mission_id": mission.id, "mission_digest": mission.digest, "work_id": work,
            "superseded_by": successor, "evidence_mission_id": evidence.id, "basis": found}
    raise DelegationError("brain.delegation.cancel_evidence_missing")


def require_cancel(graph, *, delegation, mission_id, repository_identity, brain_epoch,
                   actor, target=None):
    """Rebuild one Goal-authorized cancel at the effect boundary. Without
    ``target`` (the mission claim) the binding's own evidence is rechecked."""
    decision, _, _, answer = _require_grant(graph, delegation,
        action_class=brain_trust.CLASS_CANCEL_SUPERSEDE, repository_identity=repository_identity,
        brain_epoch=brain_epoch, actor=actor)
    if target is None:
        successor = str(delegation.get("superseded_by") or "")
        candidates = [str(delegation.get("evidence_mission_id") or "")]
    else:
        successor, candidates = _cancel_successor(target), cancel_evidence_ids(target)
    binding = _cancel_binding(graph, decision, answer, mission_id=mission_id,
        successor=successor, candidates=candidates, repository_identity=repository_identity,
        brain_epoch=brain_epoch, actor=actor)
    if binding != delegation:
        raise DelegationError("brain.delegation.binding_stale")
    return binding


def _cancel_successor(target) -> str:
    return str((target or {}).get("superseded_by") or "").upper()


def active_cancel(graph, *, mission_id, target, repository_identity, brain_epoch, actor):
    """The grant binding for one Brain cancel, or None to ask as before."""
    candidates = cancel_evidence_ids(target)
    if not candidates:
        return None
    for decision in _grant_decisions(graph, actor=actor, repository_identity=repository_identity):
        answer = _owner_answer(graph, decision, actor=actor)
        try:
            binding = _cancel_binding(graph, decision, answer, mission_id=mission_id,
                successor=_cancel_successor(target), candidates=candidates,
                repository_identity=repository_identity, brain_epoch=brain_epoch, actor=actor)
            return require_cancel(graph, delegation=binding, mission_id=mission_id, target=target,
                repository_identity=repository_identity, brain_epoch=brain_epoch, actor=actor)
        except DelegationError:
            continue
    return None


def _audit_cancel(graph, event, binding, target, decision, answer, *, brain_epoch, actor):
    mission_id = event.payload.get("mission_id")
    if (not isinstance(target, Mapping) or target.get("mission_id") != mission_id
            or binding.get("evidence_mission_id") not in cancel_evidence_ids(target)):
        return False
    try:
        rebuilt = _cancel_binding(graph, decision, answer, mission_id=mission_id,
            successor=_cancel_successor(target), candidates=[binding.get("evidence_mission_id")],
            repository_identity=binding["repository_identity"], brain_epoch=brain_epoch,
            actor=actor, before_id=event.id, basis=binding.get("basis"))
        return rebuilt == binding
    except DelegationError:
        return False


#: States a delegated landing request or delivery retry may start from. A
#: red merge gate leaves a Build at the same version, so the Mission claim
#: fence allows one landing per version; the next step is a correction.
DEPLOY_STATES = {"land": ("DRAFT_READY",),
                 "retry_delivery": ("FAILED", "RECOVERY_REQUIRED", "WAITING")}


def _state_at(graph, mission_id, before_id=None):
    """A Build's state now, or just before ``before_id`` from its recorded
    transitions."""
    if before_id is None:
        rows = graph.mission_rows(mission_id=mission_id, limit=1)
        return rows[0]["state"] if rows else None
    latest = next(iter(iter_select(graph, "Event", payload={
        "kind": "workflow.transition", "mission": mission_id}, before=before_id)), None)
    return latest.payload.get("state") if latest is not None else None


def _deploy_binding(graph, decision, answer, *, action, mission_id, repository_identity,
                    brain_epoch, actor, before_id=None):
    mission = graph.get(str(mission_id or ""))
    if mission is None or mission.type != "Mission":
        raise DelegationError("brain.delegation.deploy_target_missing")
    if action not in DEPLOY_STATES:
        raise DelegationError("brain.delegation.action_unsupported", action)
    _require_autonomous(decision, before_id=before_id)
    if (brain_trust.enforcement_path_matches(_writable_paths(mission))
            and not protected_paths_granted(decision.payload)):
        raise DelegationError("brain.delegation.enforcement_path")
    state = _state_at(graph, mission.id, before_id)
    if state not in DEPLOY_STATES[action]:
        raise DelegationError("brain.delegation.deploy_target_changed", state)
    if not _mission_covered(graph, decision.payload, mission, goal_id=decision.payload["goal_id"],
                            actor=actor, brain_epoch=brain_epoch, owner=_answer_owner(answer),
                            before_id=before_id):
        raise DelegationError("brain.delegation.mission_out_of_scope")
    return {**_grant_head(decision, answer, repository_identity),
        "action_class": brain_trust.CLASS_DEPLOY_ADJACENT, "action": action,
        "mission_id": mission.id, "mission_digest": mission.digest, "mission_state": state}


def require_deploy(graph, *, delegation, action, mission_id, repository_identity,
                   brain_epoch, actor):
    """Rebuild one Goal-authorized landing request or delivery retry at the
    effect boundary."""
    decision, _, _, answer = _require_grant(graph, delegation,
        action_class=brain_trust.CLASS_DEPLOY_ADJACENT, repository_identity=repository_identity,
        brain_epoch=brain_epoch, actor=actor)
    binding = _deploy_binding(graph, decision, answer, action=action, mission_id=mission_id,
        repository_identity=repository_identity, brain_epoch=brain_epoch, actor=actor)
    if binding != delegation:
        raise DelegationError("brain.delegation.binding_stale")
    return binding


def active_deploy(graph, *, action, mission_id, repository_identity, brain_epoch, actor):
    """The grant binding for one Brain landing or delivery retry, or None to ask."""
    for decision in _grant_decisions(graph, actor=actor, repository_identity=repository_identity):
        answer = _owner_answer(graph, decision, actor=actor)
        try:
            binding = _deploy_binding(graph, decision, answer, action=action, mission_id=mission_id,
                repository_identity=repository_identity, brain_epoch=brain_epoch, actor=actor)
            return require_deploy(graph, delegation=binding, action=action, mission_id=mission_id,
                repository_identity=repository_identity, brain_epoch=brain_epoch, actor=actor)
        except DelegationError:
            continue
    return None


def _audit_deploy(graph, event, binding, target, decision, answer, *, brain_epoch, actor):
    mission_id = event.payload.get("mission_id")
    if not isinstance(target, Mapping) or target.get("mission_id") != mission_id:
        return False
    try:
        rebuilt = _deploy_binding(graph, decision, answer, action=event.payload.get("action"),
            mission_id=mission_id, repository_identity=binding["repository_identity"],
            brain_epoch=brain_epoch, actor=actor, before_id=event.id)
        return rebuilt == binding
    except DelegationError:
        return False


def require_planning_answer(
    graph, *, delegation: Mapping[str, object] | None,
    conversation_id: str, message: str, repository_identity: str,
    brain_epoch: int, actor: str,
) -> dict[str, object]:
    """Rebuild and validate one delegated planning answer from graph facts.

    The Brain may answer the planner's clarifying questions only on a
    current Conversation head that still carries an unanswered question
    batch, within the first PLANNING_ANSWER_ROUNDS rounds of that
    interview, whose origin Idea the grant covers, with a bounded message
    that names no enforcement path. The binding pins the Conversation
    revision and the message, so an answer to a later batch never reuses
    it. Past the round budget the question waits for the owner.
    """
    if isinstance(delegation, Mapping) and delegation.get("action_class") == brain_trust.CLASS_CORRECTIVE_REPLY:
        return require_corrective_reply(graph, delegation=delegation, conversation_id=conversation_id,
            message=message, repository_identity=repository_identity, brain_epoch=brain_epoch, actor=actor)
    decision, payload, goal_id, answer = _require_grant(
        graph, delegation, action_class=brain_trust.CLASS_PLANNING_ANSWER,
        repository_identity=repository_identity, brain_epoch=brain_epoch,
        actor=actor)
    conversation = graph.get(str(conversation_id or ""))
    batch, idea = answerable_conversation(graph, conversation)
    if batch is None:
        raise DelegationError(
            "brain.delegation.planning_question_closed", conversation_id)
    if planning_round(conversation) > PLANNING_ANSWER_ROUNDS:
        raise DelegationError(
            "brain.delegation.planning_rounds_exhausted", conversation_id)
    text = str(message or "").strip()
    if (not text or len(text) > PLANNING_ANSWER_LIMIT
            or _ANSWER_FORBIDDEN.search(text)):
        raise DelegationError("brain.delegation.answer_invalid")
    if brain_trust.named_enforcement_paths({"text": text}) and not protected_paths_granted(payload):
        raise DelegationError("brain.delegation.enforcement_path")
    if not _granted_ideas(graph, payload, _idea_family_ids(graph, idea),
                          actor=actor, owner=_answer_owner(answer)):
        raise DelegationError("brain.delegation.idea_out_of_scope")
    binding = {
        **_grant_head(decision, answer, repository_identity),
        "conversation_id": conversation.id,
        "conversation_digest": str(conversation.digest),
        "idea_id": idea.id, "idea_digest": str(idea.digest),
        "message_digest": hashlib.sha256(text.encode()).hexdigest(),
        "action_class": brain_trust.CLASS_PLANNING_ANSWER,
    }
    if answer is None or delegation != binding:
        raise DelegationError("brain.delegation.binding_stale")
    return binding


def active_planning_answer(
    graph, *, conversation_id: str, message: str, repository_identity: str,
    brain_epoch: int, actor: str,
) -> dict[str, object] | None:
    """Return the current planning-answer binding, if a grant covers it."""
    conversation = graph.get(str(conversation_id or ""))
    batch, idea = answerable_conversation(graph, conversation)
    if batch is None:
        return None
    text = str(message or "").strip()
    for decision in _grant_decisions(graph, actor=actor, repository_identity=repository_identity):
        answer = _owner_answer(graph, decision, actor=actor)
        candidate = {
            **_grant_head(decision, answer, repository_identity),
            "conversation_id": conversation.id,
            "conversation_digest": str(conversation.digest),
            "idea_id": idea.id, "idea_digest": str(idea.digest),
            "message_digest": hashlib.sha256(text.encode()).hexdigest(),
            "action_class": brain_trust.CLASS_PLANNING_ANSWER,
        }
        try:
            return require_planning_answer(
                graph, delegation=candidate, conversation_id=conversation.id,
                message=text, repository_identity=repository_identity,
                brain_epoch=brain_epoch, actor=actor)
        except DelegationError:
            continue
    return None


def active_plan_grant(
    graph, *, idea_id: str, engine: str, idea_in_repository: bool,
    repository_identity: str, brain_epoch: int, actor: str,
    execution_engine: str | None = None, review_engine: str | None = None,
) -> dict[str, object] | None:
    """Return the current exact planning binding, if one exists."""
    from .brain_planning import phase_values
    controls = phase_values({'execution_engine': execution_engine, 'review_engine': review_engine})
    idea = graph.get(str(idea_id or ""))
    if idea is None or idea.type != "Idea":
        return None
    for decision in _grant_decisions(graph, actor=actor, repository_identity=repository_identity):
        answer = _owner_answer(graph, decision, actor=actor)
        candidate = {
            **_grant_head(decision, answer, repository_identity),
            "idea_id": idea.id, "idea_digest": str(idea.digest),
            "engine": engine,
            "action_class": brain_trust.CLASS_PLAN_QUEUED,
            **controls,
        }
        try:
            return require_plan_queued(
                graph, delegation=candidate, idea_id=idea.id, engine=engine,
                idea_in_repository=idea_in_repository,
                repository_identity=repository_identity,
                brain_epoch=brain_epoch, actor=actor, **controls)
        except DelegationError:
            continue
    return None


def require_retry(
    graph, *, delegation: Mapping[str, object] | None, action: str,
    mission_id: str, mission_version: str, world_digest: str,
    mission_state: str, diagnosis_id: str, diagnosis_digest: str,
    attempts_consumed: object, repository_identity: str, brain_epoch: int,
    actor: str,
) -> dict[str, object]:
    """Rebuild and validate one delegated budgeted retry from graph facts.

    The Mission must be one the Goal produced (planned under it from a
    named Idea) or one the Goal names outright; the retry must be the
    disposition of a recorded recovery diagnosis for that exact Mission,
    inside that diagnosis's budget, from FAILED or RECOVERY_REQUIRED
    (deliberately narrower than the diagnosis tree, which also retries
    from RECOMPOSE_BLOCKED); and the Mission may touch no enforcement path.
    """
    decision, payload, goal_id, answer = _require_grant(
        graph, delegation, action_class=brain_trust.CLASS_RETRY,
        repository_identity=repository_identity, brain_epoch=brain_epoch,
        actor=actor)
    if action not in RETRY_ACTIONS:
        raise DelegationError("brain.delegation.action_unsupported", action)
    if not mission_version or not world_digest:
        raise DelegationError("brain.delegation.binding_required")
    mission = graph.get(str(mission_id or ""))
    if mission is None or mission.type != "Mission":
        raise DelegationError("brain.delegation.mission_missing", mission_id)
    if (brain_trust.enforcement_path_matches(_writable_paths(mission))
            and not protected_paths_granted(payload)):
        raise DelegationError("brain.delegation.enforcement_path")
    if mission_state not in RETRY_STATES:
        raise DelegationError(
            "brain.delegation.retry_state_invalid", mission_state)
    if not _mission_covered(graph, payload, mission, goal_id=goal_id,
                            actor=actor, brain_epoch=brain_epoch,
                            owner=_answer_owner(answer)):
        raise DelegationError("brain.delegation.mission_not_goal_produced")
    diagnosis = graph.get(str(diagnosis_id or ""))
    proposed = (diagnosis.payload.get("proposed_action")
                if diagnosis is not None else None)
    if (diagnosis is None or diagnosis.type != "Event"
            or diagnosis.provenance.get("creator") != actor
            or diagnosis.payload.get("kind") != RECOVERY_DIAGNOSIS_KIND
            or diagnosis.payload.get("mission_id") != mission.id
            or diagnosis.payload.get("disposition") != action
            or not isinstance(proposed, Mapping)
            or proposed.get("action") != action
            or not diagnosis_digest
            or diagnosis.payload.get("digest") != diagnosis_digest):
        raise DelegationError(
            "brain.delegation.retry_diagnosis_invalid", diagnosis_id)
    budget_limit = diagnosis.payload.get("budget_limit")
    if (type(budget_limit) is not int or budget_limit <= 0
            or type(attempts_consumed) is not int or attempts_consumed < 0
            or attempts_consumed >= budget_limit):
        raise DelegationError("brain.delegation.retry_budget_exhausted", {
            "budget_limit": budget_limit,
            "attempts_consumed": attempts_consumed,
        })
    binding = RetryGrantBinding(
        **_grant_head(decision, answer, repository_identity),
        action=action, mission_id=mission.id,
        mission_version=mission_version, world_digest=world_digest,
        mission_state=mission_state, diagnosis_id=diagnosis.id,
        diagnosis_digest=diagnosis_digest, budget_limit=budget_limit,
        attempts_consumed=attempts_consumed,
    ).as_dict()
    if dict(delegation) != binding:
        raise DelegationError("brain.delegation.binding_stale")
    return binding


def active_retry_grant(
    graph, *, action: str, mission_id: str, mission_version: str,
    world_digest: str, mission_state: str, diagnosis_id: str,
    diagnosis_digest: str, attempts_consumed: object,
    repository_identity: str, brain_epoch: int, actor: str,
) -> dict[str, object] | None:
    """Return the current exact retry binding, if one exists."""
    diagnosis = graph.get(str(diagnosis_id or ""))
    budget_limit = (diagnosis.payload.get("budget_limit")
                    if diagnosis is not None else None)
    for decision in _grant_decisions(graph, actor=actor, repository_identity=repository_identity):
        answer = _owner_answer(graph, decision, actor=actor)
        candidate = {
            **_grant_head(decision, answer, repository_identity),
            "action": action, "mission_id": mission_id,
            "mission_version": mission_version,
            "world_digest": world_digest, "mission_state": mission_state,
            "diagnosis_id": diagnosis.id if diagnosis is not None else "",
            "diagnosis_digest": diagnosis_digest,
            "budget_limit": budget_limit,
            "attempts_consumed": attempts_consumed,
            "action_class": brain_trust.CLASS_RETRY,
        }
        try:
            return require_retry(
                graph, delegation=candidate, action=action,
                mission_id=mission_id, mission_version=mission_version,
                world_digest=world_digest, mission_state=mission_state,
                diagnosis_id=diagnosis_id, diagnosis_digest=diagnosis_digest,
                attempts_consumed=attempts_consumed,
                repository_identity=repository_identity,
                brain_epoch=brain_epoch, actor=actor)
        except DelegationError:
            continue
    return None


def _sensed_mission_approval(
    graph, *, service, proposal, target, repository_identity, brain_epoch, actor,
):
    mission_id = str(proposal.get("mission_id")
                     or target.get("mission_id") or "")
    mission_version = str(proposal.get("mission_version") or "")
    world_digest = str(proposal.get("world_digest") or "")
    try:
        detail = service.show(mission_id)
        readiness = detail.get("spec_readiness")
        repository = (detail.get("mission") or {}).get("repository") or {}
        if (not mission_id or not mission_version or not world_digest
                or not isinstance(readiness, Mapping)
                or readiness.get("ready") is not True):
            raise ValueError("approval is not bound to ready sensed state")
        return active_mission_approval(
            graph, mission_id=mission_id, mission_version=mission_version,
            world_digest=world_digest,
            mission_digest=str(detail["mission_digest"]),
            base_commit=str(repository["base_commit"]),
            repository_identity=repository_identity,
            brain_epoch=brain_epoch, actor=actor)
    except (KeyError, TypeError, ValueError):
        return None


def delegated_provenance(
    graph, *, service, classification, proposal: Mapping[str, object],
    context: Mapping[str, object], eligible: Mapping[str, object],
    mode: str, repository_identity: str, brain_epoch: int, actor: str,
    prefer_grant: bool = False,
) -> dict[str, object] | None:
    """The grant binding that lets this proposal skip its ask-first card.

    Mission approval is covered whenever the sensed mission is ready and the
    Goal produced it. An eligible planning action uses its current Goal
    grant before ledger graduation, so delegated work needs no ratification.
    Retry still requires ask-first eligibility. Enforcement paths refuse.
    ``None`` means: ask, exactly as before the grant existed.
    """
    if classification.affected_enforcement_paths or always_asks(classification.action_class):
        return None
    action_class = classification.action_class
    target = proposal.get("target") or {}
    if action_class == 'planning_amendment':
        from .brain_scope_narrowing import active
        return active(graph, service, proposal, repository_identity=repository_identity,
                      brain_epoch=brain_epoch, actor=actor)
    if action_class == brain_trust.CLASS_PLANNING_RETRY:
        from .brain_planning import active_retry_grant as active_planning_retry_grant
        return active_planning_retry_grant(graph, context, identity=repository_identity, epoch=brain_epoch, actor=actor)
    if action_class == brain_trust.CLASS_SUBMIT_IDEA:
        return active_submit_idea_grant(
            graph, text=target.get("text"), engine=target.get("engine"),
            repository_identity=repository_identity, brain_epoch=brain_epoch, actor=actor)
    if action_class == brain_trust.CLASS_MISSION_APPROVAL:
        return _sensed_mission_approval(
            graph, service=service, proposal=proposal, target=target,
            repository_identity=repository_identity, brain_epoch=brain_epoch, actor=actor)
    if action_class == brain_trust.CLASS_CANCEL_SUPERSEDE:
        return active_cancel(
            graph, mission_id=str(target.get("mission_id") or ""), target=target,
            repository_identity=repository_identity, brain_epoch=brain_epoch, actor=actor)
    if action_class == brain_trust.CLASS_DEPLOY_ADJACENT:
        return active_deploy(
            graph, action=str(proposal.get("action") or ""),
            mission_id=str(target.get("mission_id") or ""),
            repository_identity=repository_identity, brain_epoch=brain_epoch, actor=actor)
    if action_class == brain_trust.CLASS_CORRECTIVE_REPLY:
        return active_corrective_reply(
            graph, mission_id=str(proposal.get("mission_id") or context.get("mission_id") or ""),
            conversation_id=str(target.get("conversation_id") or ""), message=str(target.get("message") or ""),
            repository_identity=repository_identity, brain_epoch=brain_epoch, actor=actor)
    if action_class == brain_trust.CLASS_PLAN_QUEUED and eligible.get("eligible") is True:
        from .brain_planning import phase_values
        return active_plan_grant(
            graph, idea_id=str(target.get("idea_id") or ""),
            engine=str(target.get("engine") or ""),
            idea_in_repository=context.get("idea_in_repository") is True,
            repository_identity=repository_identity,
            brain_epoch=brain_epoch, actor=actor, **phase_values(target))
    if mode != "ask_first" or eligible.get("eligible") is not True:
        return None
    if action_class == brain_trust.CLASS_DERIVED_IDEA:
        goal = graph.get(str(context.get("goal_id") or ""))
        if goal is None:
            return None
        return active_derived_idea_grant(
            graph, evidence_id=target.get("evidence_id"), text=target.get("text"),
            contract=parse_goal_contract(goal.payload.get("statement")),
            repository_identity=repository_identity, brain_epoch=brain_epoch, actor=actor)
    if action_class == brain_trust.CLASS_PLANNING_ANSWER:
        return active_planning_answer(
            graph, conversation_id=str(target.get("conversation_id") or ""),
            message=str(target.get("message") or ""),
            repository_identity=repository_identity,
            brain_epoch=brain_epoch, actor=actor)
    if action_class == brain_trust.CLASS_RETRY:
        return active_retry_grant(
            graph, action=str(proposal.get("action") or ""),
            mission_id=str(context.get("mission_id") or ""),
            mission_version=str(proposal.get("mission_version") or ""),
            world_digest=str(proposal.get("world_digest") or ""),
            mission_state=str(context.get("mission_state") or ""),
            diagnosis_id=str(context.get("recovery_diagnosis_id") or ""),
            diagnosis_digest=str(context.get("recovery_diagnosis_digest") or ""),
            attempts_consumed=context.get("recovery_attempts"),
            repository_identity=repository_identity,
            brain_epoch=brain_epoch, actor=actor)
    return None


def _goal_active_before(graph, goal, *, before_id: str, brain_epoch: int,
                        actor: str) -> bool:
    """Whether ``goal`` was still active when the node ``before_id`` was
    recorded: no superseding Memory and no pause/complete lifecycle Event
    precedes it. Both facts are append-only and id-ordered, so this is an
    exact after-the-fact answer, unlike Idea status or a retry budget."""
    if any(node.type == "Memory" and node.id < before_id
           for _, node in graph.neighbors(
               goal.id, edge_type="supersedes", direction="in")):
        return False
    events = select_nodes(graph, 'Event', payload={'kind': 'operator_brain.goal_lifecycle',
        'goal_id': goal.id, 'brain_epoch': brain_epoch, 'agent_role': 'operator'},
        provenance={'creator': actor}, before=before_id, limit=1)
    return not events or events[0].payload.get('action') in (None, 'resume')


def _audit_planning_answer(graph, action_event, binding, target, dp, *, actor, answer):
    conversation = graph.get(str(binding.get("conversation_id") or ""))
    idea = graph.get(str(binding.get("idea_id") or ""))
    message = str((target.get("message") if isinstance(target, Mapping)
                   else "") or "").strip()
    return bool(
        conversation is not None and conversation.type == "Conversation"
        and isinstance(target, Mapping)
        and target.get("conversation_id") == conversation.id
        and conversation.id < action_event.id
        and str(conversation.digest) == binding.get("conversation_digest")
        and isinstance((conversation.payload.get("planning_interview")
                        or {}).get("question_batch"), str)
        and not (conversation.payload.get("planning_interview")
                 or {}).get("owner_answer")
        and planning_round(conversation) <= PLANNING_ANSWER_ROUNDS
        and all(linked.id > action_event.id for _, linked in graph.neighbors(
            conversation.id, edge_type="supersedes", direction="in"))
        and not _ANSWER_FORBIDDEN.search(message)
        and idea is not None and idea.type == "Idea"
        and str(idea.digest) == binding.get("idea_digest")
        and message and (protected_paths_granted(dp) or not brain_trust.named_enforcement_paths(
            {"text": message}))
        and hashlib.sha256(message.encode()).hexdigest()
        == binding.get("message_digest")
        and _granted_ideas(
            graph, dp, _idea_family_ids(graph, idea), actor=actor,
            owner=_answer_owner(answer), before_id=action_event.id))


def _submitted_idea(graph, action_event):
    result = action_event.payload.get("result") or {}
    if isinstance(result, Mapping) and any(value is not None and value != '' and not isinstance(value, str)
            for value in (result.get('idea_id'), result.get('id'))):
        return None
    idea_id = (result.get("idea_id") or result.get("id")) if isinstance(result, Mapping) else None
    if isinstance(idea_id, str):
        return graph.get(idea_id)
    conversation_id = result.get('conversation_id') if isinstance(result, Mapping) else None
    conversation = graph.get(conversation_id) if isinstance(conversation_id, str) else None
    if (conversation is None or conversation.type != 'Conversation' or conversation.id >= action_event.id
            or graph.neighbors(conversation.id, edge_type='supersedes', direction='out')):
        return None
    origins = [node for edge, node in graph.neighbors(conversation.id, edge_type='derived_from', direction='out')
               if node.type == 'Idea' and node.id < conversation.id and edge.created_at <= action_event.created_at]
    return origins[0] if len(origins) == 1 else None


def _audit_submitted(graph, action_event, binding, target, dp, *, actor):
    text = target.get("text") if isinstance(target, Mapping) else None
    idea = _submitted_idea(graph, action_event)
    return bool(
        dp.get("scope_kind") == SCOPE_GOAL_BOUND
        and isinstance(text, str) and text.strip()
        and hashlib.sha256(text.encode()).hexdigest() == binding.get("text_digest")
        and target.get("engine") == binding.get("engine")
        and not brain_trust.named_enforcement_paths({"text": text})
        and idea is not None and idea.type == "Idea"
        and idea.provenance.get("creator") == actor
        and idea.id < action_event.id and idea.payload.get("text") == text)


def audit_delegated_effect(
    graph, action_event, *, brain_epoch: int = 2,
    actor: str = brain_trust.OPERATOR_ACTOR, owner_actors=None,
) -> bool:
    """After-the-fact audit of one ``goal_delegated`` effect from graph facts.

    A delegated effect opens no authorization Decision and no ratification
    card, so this is the only check that a recorded ``goal_delegated``
    success really was covered by an owner grant. Everything immutable is
    replayed: the binding must name a contract-2 delegation Decision the
    Brain created for the effect's own goal and repository, covering the
    effect's class; its one owner authorize Answer (by one of
    ``owner_actors`` when given) must precede the effect; the goal must
    have been active when the effect was recorded; a planning must target
    a named Idea, an approval or retry a Mission the goal named or planned
    that touches no enforcement path; and a retry must cite a Brain
    recovery diagnosis for that Mission and disposition recorded before
    the effect. Live state that legitimately moves afterwards (Idea still
    queued, retry budget, mission state) is not replayed.
    """
    payload = action_event.payload
    binding = payload.get("goal_delegation")
    from . import brain_scope_narrowing
    if brain_scope_narrowing.is_binding(binding):
        return brain_scope_narrowing.audit(graph, action_event, owner_actors=owner_actors)
    from .brain_maintenance import is_binding, audit
    if is_binding(binding):
        return audit(graph, action_event, owner_actors=owner_actors)
    if (payload.get("authorization_mode") != AUTHORIZATION_MODE
            or not isinstance(binding, Mapping)
            or action_event.provenance.get("creator") != actor):
        return False
    action = str(payload.get("action") or "")
    action_class = brain_trust.classify_action({
        "action": action, "target": payload.get("target"), "planning_answer": (
            payload.get("action_class") == brain_trust.CLASS_PLANNING_ANSWER),
        "spec_correction": payload.get("action_class") == brain_trust.CLASS_CORRECTIVE_REPLY,
    }).action_class
    if (action_class not in AUDITED_ACTION_CLASSES
            or binding.get("action_class") != action_class):
        return False
    if action_class == brain_trust.CLASS_DERIVED_IDEA:
        prior = _audited_derivations(
            graph, payload.get("standing_intent_id"), brain_epoch=brain_epoch,
            actor=actor, before_id=action_event.id)
        return _audit_derived(graph, action_event, consumed=len(prior),
                              brain_epoch=brain_epoch, actor=actor,
                              owner_actors=owner_actors)
    decision = graph.get(str(binding.get("decision_id") or ""))
    if (decision is None or decision.type != "Decision"
            or decision.provenance.get("creator") != actor
            or decision.id >= action_event.id):
        return False
    dp = decision.payload
    goal_id = str(dp.get("goal_id") or "")
    goal = graph.get(goal_id)
    classes = dp.get("action_classes")
    if (dp.get("kind") != KIND
            or dp.get("delegation_contract_version") != CONTRACT_VERSION
            or dp.get("brain_epoch") != brain_epoch
            or dp.get("agent_role") != "operator"
            or not isinstance(classes, list) or action_class not in classes
            or dp.get("repository_identity") != payload.get("repository_identity")
            or dp.get("repository_identity") != binding.get("repository_identity")
            or goal_id != payload.get("standing_intent_id")
            or goal_id != binding.get("goal_id")
            or goal is None or goal.digest != dp.get("goal_digest")
            or not _scope_fits_goal(dp.get("scope_kind", SCOPE_EXACT), goal)
            or binding.get("goal_digest") != dp.get("goal_digest")
            or not any(
                linked.id == goal_id and linked.type == "Memory"
                for _, linked in graph.neighbors(
                    decision.id, edge_type="decides", direction="out"))
            or not _goal_active_before(
                graph, goal, before_id=action_event.id,
                brain_epoch=brain_epoch, actor=actor)):
        return False
    answer = _owner_answer(graph, decision, actor=actor)
    if (answer is None or answer.id != binding.get("answer_id")
            or answer.id >= action_event.id
            or binding.get("delegated_by") != answer.provenance.get("creator")
            or (owner_actors is not None
                and answer.provenance.get("creator") not in set(owner_actors))):
        return False
    target = payload.get("target") or {}
    if action_class == brain_trust.CLASS_DEPLOY_ADJACENT:
        return _audit_deploy(graph, action_event, binding, target, decision, answer,
                             brain_epoch=brain_epoch, actor=actor)
    if action_class == brain_trust.CLASS_CANCEL_SUPERSEDE:
        return _audit_cancel(graph, action_event, binding, target, decision, answer,
                             brain_epoch=brain_epoch, actor=actor)
    if action_class == brain_trust.CLASS_CORRECTIVE_REPLY:
        return _audit_corrective_reply(graph, action_event, binding, target, decision, answer,
                                        brain_epoch=brain_epoch, actor=actor)
    if action_class == brain_trust.CLASS_PLANNING_RETRY:
        from .brain_planning import audit_retry
        return audit_retry(graph, action_event, binding, target, dp, actor=actor, owner=_answer_owner(answer))
    if action_class == brain_trust.CLASS_SUBMIT_IDEA:
        return _audit_submitted(graph, action_event, binding, target, dp, actor=actor)
    if action_class == brain_trust.CLASS_PLANNING_ANSWER:
        return _audit_planning_answer(
            graph, action_event, binding, target, dp, actor=actor, answer=answer)
    if action_class == brain_trust.CLASS_PLAN_QUEUED:
        from .brain_planning import phase_values
        idea_id = str(binding.get("idea_id") or "")
        idea = graph.get(idea_id)
        named, unchanged_required = _planning_ideas(
            graph, dp, idea, actor=actor, owner=_answer_owner(answer),
            before_id=action_event.id)
        return bool(
            idea is not None and idea.type == "Idea"
            and isinstance(target, Mapping) and target.get("idea_id") == idea_id
            and target.get("engine") == binding.get("engine")
            and phase_values(target) == phase_values(binding)
            and binding.get("idea_digest") == idea.digest
            and named and (not unchanged_required or _unchanged_idea(graph, idea, named)))
    mission_id = str(binding.get("mission_id") or "")
    mission = graph.get(mission_id)
    if (mission is None or mission.type != "Mission"
            or payload.get("mission_id") != mission_id
            or (isinstance(target, Mapping)
                and target.get("mission_id") not in (None, mission_id))
            or (brain_trust.enforcement_path_matches(_writable_paths(mission))
                and not protected_paths_granted(dp))):
        return False
    if not _mission_covered(graph, dp, mission, goal_id=goal_id,
                            actor=actor, brain_epoch=brain_epoch,
                            owner=_answer_owner(answer)):
        return False
    if action_class != brain_trust.CLASS_RETRY:
        return True
    diagnosis = graph.get(str(binding.get("diagnosis_id") or ""))
    proposed = (diagnosis.payload.get("proposed_action")
                if diagnosis is not None else None)
    return bool(
        diagnosis is not None and diagnosis.type == "Event"
        and diagnosis.id < action_event.id
        and diagnosis.provenance.get("creator") == actor
        and diagnosis.payload.get("kind") == RECOVERY_DIAGNOSIS_KIND
        and diagnosis.payload.get("mission_id") == mission.id
        and diagnosis.payload.get("disposition") == action
        and binding.get("action") == action
        and isinstance(proposed, Mapping) and proposed.get("action") == action
        and diagnosis.payload.get("digest") == binding.get("diagnosis_digest"))


def _goal_ratification_grants(graph, goal, *, brain_epoch, actor):
    """Use recorded canonical repository identities; never probe a checkout."""
    root = (goal.payload.get("scope") or {}).get("repo_root")
    from .brain_maintenance import historical_grants
    return historical_grants(graph, goal) + [d for d in _grant_decisions(graph, actor=actor, goal_id=goal.id)
            if d.payload.get("goal_digest") == goal.digest
            and d.payload.get("repo_root") == root
            and d.payload.get("brain_epoch") == brain_epoch
            and d.payload.get("agent_role") == "operator"
            and d.payload.get("delegation_contract_version") == CONTRACT_VERSION]


def _effect_mission(graph, event):
    payload = event.payload
    binding = payload.get("goal_delegation") or {}
    if not isinstance(binding, Mapping):
        binding = {}
    action = payload.get("action")
    from . import brain_scope_narrowing
    if brain_scope_narrowing.is_binding(binding):
        mission_id = brain_scope_narrowing.result_mission_id(graph, event)
    elif action == 'land' and (payload.get('result') or {}).get('admission_only') is True:
        from .storage.landing_jobs import completed_mission
        mission_id = completed_mission(graph, event)
    elif binding.get('schema') == 'agentos.goal-maintenance.v1' and action == 'reply':
        from .brain_maintenance import reply_result_mission_id
        mission_id = reply_result_mission_id(graph, event)
    elif action == "plan_queued":
        mission_id = plan_action_mission_id(graph, event)
    elif action == 'retry_planning':
        from .brain_planning import result_mission_id
        mission_id = result_mission_id(graph, event)
    elif action == "submit_idea":
        idea = graph.get(_derived_idea_id(graph, event) or "")
        family = _idea_family_ids(graph, idea) if idea else set()
        missions = [m for m in iter_select(graph, 'Mission')
                    if (origin := resolve_origin_idea(graph, m)) is not None
                    and origin.id in family]
        # Multiple Mission outcomes are ambiguous, never pick a passing one.
        mission_id = missions[0].id if len(missions) == 1 else None
    elif binding.get("action_class") == brain_trust.CLASS_PLANNING_ANSWER:
        from .storage.brain_planning import conversation_mission
        mission_id = conversation_mission(graph, binding.get('conversation_id'))
    else:
        mission_id = payload.get("mission_id")
    mission = graph.get(mission_id) if isinstance(mission_id, str) else None
    return mission if mission is not None and mission.type == "Mission" else None


def _effect_outcome(graph, event, goal, *, actor, brain_epoch):
    from . import goal_acceptance
    from .projections import canonical_mission_rows
    mission = _effect_mission(graph, event)
    missing = {"mission_id": None, "terminal_state": None,
               "acceptance_signal": "not_recorded"}
    root = (goal.payload.get("scope") or {}).get("repo_root")
    if mission is None or _repository(mission).get("root") != root:
        return missing
    rows = canonical_mission_rows(graph, mission_id=mission.id)
    state = rows[0]["state"] if rows else brain_trust._mission_terminal_state(
        graph, mission.id)
    outcome = {**missing, "mission_id": mission.id, "terminal_state": state}
    try:
        _, commit = goal_acceptance._binding(graph, mission.id)
    except ValueError:
        return outcome
    records = graph.events_with_kind_prefix(
        kind_prefix=goal_acceptance.KIND, creator=actor, newest_first=True,
        payload_equals={"kind": goal_acceptance.KIND,
                        "mission_id": mission.id, "merge_commit": commit,
                        "standing_intent_id": goal.id, "goal_digest": goal.digest,
                        "repo_root": root, "brain_epoch": brain_epoch,
                        "agent_role": "operator"}, limit=1)
    if records:
        outcome["acceptance_signal"] = records[0].payload.get("signal") or "not_recorded"
    return outcome


def goal_ratification_batch(graph, *, goal, brain_epoch, actor, owner_actors) -> dict:
    """Pure graph projection of every delegated success, including failed audits."""
    if not _goal_identity(goal, brain_epoch=brain_epoch, actor=actor):
        return {}
    grants = _goal_ratification_grants(graph, goal, brain_epoch=brain_epoch, actor=actor)
    identities = {d.payload.get("repository_identity") for d in grants}
    if len(identities) != 1 or not all(isinstance(i, str) and i for i in identities):
        return {}
    identity = identities.pop()
    events = list(iter_select(graph, 'Event', payload={'kind': brain_trust.ACTION_EVENT_KIND,
        'status': 'success', 'authorization_mode': AUTHORIZATION_MODE,
        'standing_intent_id': goal.id, 'repository_identity': identity}, newest_first=False))
    effects = []
    for event in events:
        from .storage.landing_jobs import non_effect_admission
        from . import brain_scope_narrowing
        if non_effect_admission(graph, event) or brain_scope_narrowing.non_effect_admission(graph, event):
            continue
        payload = event.payload
        action_class = brain_trust.classify_action({
            "action": payload.get("action"), "target": payload.get("target"),
            "planning_answer": payload.get("action_class")
            == brain_trust.CLASS_PLANNING_ANSWER}).action_class
        effects.append({
            "action_event_id": event.id, "action_class": action_class,
            "audit": audit_delegated_effect(
                graph, event, brain_epoch=brain_epoch, actor=actor, owner_actors=owner_actors),
            **_effect_outcome(graph, event, goal, actor=actor, brain_epoch=brain_epoch)})
    effects.sort(key=lambda e: (e["action_class"], e["action_event_id"]))
    return {"kind": brain_trust.GOAL_RATIFICATION_KIND,
            "trust_contract_version": brain_trust.CONTRACT_VERSION,
            "repository_identity": identity, "goal_id": goal.id, "goal_digest": goal.digest,
            "brain_epoch": brain_epoch, "agent_role": "operator",
            "action_classes": sorted({e["action_class"] for e in effects}), "effects": effects}


def goal_ratification_question(batch):
    effects = batch["effects"]
    merged = sum(e["terminal_state"] == "MERGED" for e in effects)
    passed = sum(e["acceptance_signal"] == "passed" for e in effects)
    lines = [f"Review {len(effects)} delegated effects for this Goal. "
             f"Classes: {', '.join(batch['action_classes'])}. "
             f"{merged} merged; {passed} passed acceptance."]
    lines.extend(
        f"{e['action_event_id']} ({e['action_class']}), Mission {e['mission_id'] or 'missing'}: "
        f"audit {'passed' if e['audit'] else 'failed'}; "
        f"terminal {e['terminal_state'] or 'missing'}; acceptance {e['acceptance_signal']}."
        for e in effects)
    lines.append("Ratify counts once per eligible class per Goal: every effect in that class "
                 "must pass audit and be MERGED or ALREADY_SATISFIED. "
                 "Acceptance informs your judgment. "
                 "Reverse resets trust for the listed classes.")
    return "\n".join(lines)


def open_goal_ratification(brain, goal_id, *, brain_epoch):
    graph, goal = brain.graph, brain.graph.require(goal_id)
    with graph.transaction():
        batch = goal_ratification_batch(graph, goal=goal, brain_epoch=brain_epoch,
                                       actor=brain.actor, owner_actors=None)
        if not batch.get("effects"):
            return
        existing = select_nodes(graph, 'Decision', payload={'kind': brain_trust.GOAL_RATIFICATION_KIND,
            'repository_identity': batch['repository_identity'], 'goal_digest': goal.digest}, limit=1)
        if existing:
            return
        decision = graph.put_node("Decision", {
            **batch, "repo_root": brain.repo_root, "title": "Review delegated Goal outcomes",
            "question": goal_ratification_question(batch), "options": ["ratify", "reverse"],
            "option_labels": {"ratify": "Ratify", "reverse": "Reverse"},
            approval_binding.BINDING_FIELD: approval_binding.issue(
                approval_binding.action_digest(batch)),
        }, {"creator": brain.actor})
        graph.put_edge(decision.id, goal.id, "decides")
    brain.service.notifier.notify(decision)


def defer_on_grant_card(brain, proposal, decision_event, card):
    """Record the deferred proposal and wait on the Goal's Delegate card."""
    from .brain import BRAIN_EPOCH, _CARRIED_PROPOSAL_FIELDS, _present
    event = brain._event(DEFERRAL_KIND, {
        "repo_root": brain.repo_root,
        "brain_epoch": BRAIN_EPOCH,
        "agent_role": "operator",
        "standing_intent_id": decision_event.payload.get("standing_intent_id"),
        "grant_decision_id": card.id,
        "decision_event_id": decision_event.id,
        "action": proposal["action"],
        "target": proposal["target"],
        "rationale": proposal["rationale"],
        **_present(proposal, "message"),
        **_present(proposal, *_CARRIED_PROPOSAL_FIELDS),
        "report": DEFERRAL_REPORT,
    }, decision_event.id)
    return {
        "status": "awaiting_human",
        "decision_id": card.id,
        "event_id": event.id,
        "report": DEFERRAL_REPORT,
    }


def _replayable(brain, deferral, intent, *, brain_epoch):
    payload = deferral.payload
    if intent is None or payload.get("standing_intent_id") != intent.id:
        return None
    if payload.get("brain_epoch") != brain_epoch:
        return None
    if deferral.provenance.get("creator") != brain.actor:
        return None
    if not brain._same_repository(payload.get("repo_root")):
        return None
    card = brain.graph.get(payload.get("grant_decision_id"))
    if card is None:
        return None
    for _, neighbor in brain.graph.neighbors(
            deferral.id, edge_type="derived_from", direction="in"):
        if neighbor.payload.get("kind") == DEFERRAL_REPLAY_KIND:
            return None
    if _owner_answer(brain.graph, card, actor=brain.actor) is None:
        return None
    return card


def replay_deferred_proposals(brain, intent) -> list[dict]:
    """Execute or escalate each once-authorized deferred proposal."""
    from .brain import BRAIN_EPOCH, _CARRIED_PROPOSAL_FIELDS, _present
    results = []
    for deferral in brain.graph.iter_events_matching(
            kind=DEFERRAL_KIND, newest_first=False):
        if _replayable(brain, deferral, intent, brain_epoch=BRAIN_EPOCH) is None:
            continue
        payload = deferral.payload
        brain._event(DEFERRAL_REPLAY_KIND, {
            "repo_root": brain.repo_root,
            "standing_intent_id": payload.get("standing_intent_id"),
            "grant_decision_id": payload.get("grant_decision_id"),
            "action": payload.get("action"),
            "report": DEFERRAL_REPORT,
        }, deferral.id)
        proposal = {
            "action": payload.get("action"),
            "target": payload.get("target") or {},
            "rationale": payload.get("rationale") or "",
            "ask_first": True,
            **_present(payload, "message"),
            **_present(payload, *_CARRIED_PROPOSAL_FIELDS),
        }
        _classification, trust = brain._trust_provenance(proposal, observed_world_digest=payload.get('state_digest'))
        if trust.get("authorization_mode") != "ask_first":
            results.append(brain._execute(
                proposal, source=deferral.id, trust_provenance=trust))
        else:
            results.append(brain._escalate(
                proposal, brain.graph.require(payload["decision_event_id"])))
    return results


def withdraw_grant_covered_cards(brain, goal_id: str) -> list[dict]:
    """Withdraw unanswered Operator cards the owner's grant now covers and
    carry out their proposals under the grant.

    A card opened before the goal's delegation was authorized would
    otherwise park the Operator forever: the grant never reaches an
    already-open card, and answering the card is exactly the owner touch
    the grant exists to remove. Rebuild each pending proposal's trust from
    current facts; when it is now goal-delegated, withdraw the card and
    execute the very proposal it carried (the live 2026-09-03 run showed
    the model reading its own earlier "waiting" note and holding instead
    of re-proposing). Effect-time validation of the grant still runs.
    """
    results: list[dict] = []
    for decision in brain._pending_authorizations():
        payload = decision.payload
        if (payload.get("standing_intent_id") != goal_id
                or brain._authorization_answer(decision) is not None):
            # An owner's authorize or reject is never overwritten; the
            # step resumes it exactly as recorded.
            continue
        proposal = {
            "action": payload.get("action"),
            "target": payload.get("target") or {},
            "rationale": payload.get("rationale") or "",
            **{key: payload[key] for key in (
                "mission_id", "mission_version", "world_digest",
                "advance_after_approval", "spec_correction",
                "spec_shape_rationale") if payload.get(key) is not None},
        }
        extra = {key: value for key, value in payload.items()
                 if key.startswith("recovery_")}
        try:
            _classification, trust = brain._trust_provenance(
                proposal, extra=extra or None, observed_world_digest=payload.get('state_digest'))
        except Exception:
            # Fail closed (the card stays, the Operator stays parked) but
            # never silently: this is the live "parked forever" shape.
            traceback.print_exc()
            continue
        if trust.get("authorization_mode") != AUTHORIZATION_MODE:
            continue
        answer = brain.graph.put_node("Answer", {
            "choice": "withdrawn", "reason": "grant_covers_action",
            "approver": "agentos",
        }, {"creator": "agentos"})
        brain.graph.put_edge(answer.id, decision.id, "answers")
        source = payload.get("decision_event_id")
        if isinstance(source, str) and source:
            # The owner's grant is the authorization; the original decision
            # Event is the effect's source so the action stays bound to the
            # goal that proposed it. The outcome (acted, refused, failed)
            # is returned so the step reports it instead of a model turn.
            results.append(brain._execute(
                proposal, source=source, trust_provenance=trust))
    return results


def withdraw_superseded_cards(brain) -> list[dict]:
    """Withdraw pending cards the world has moved past: a Mission version
    that changed since the card opened, or a grant that now covers it.
    Returns the outcomes of proposals carried out under a grant. Only the
    Operator with an active goal has cards; anyone else gets nothing."""
    intent = (brain._active_intent_node()
              if brain.role == "operator" else None)
    if intent is None or not brain._pending_authorizations():
        return []
    brain._withdraw_stale_mission_authorizations(intent.id)
    return withdraw_grant_covered_cards(brain, intent.id)


def open_action_ratification(brain, action_event) -> None:
    with brain.graph.transaction():
        decision = _action_ratification(brain, action_event)
    if decision is not None:
        brain.service.notifier.notify(decision)


def _action_ratification(brain, action_event):
    payload = action_event.payload
    if (payload.get("status") != "success"
            or payload.get("trust_band") != brain_trust.BAND_GRADUATING
            or payload.get("authorization_mode") != "do_and_report"
            or (payload.get("eligibility") or {}).get("eligible") is not True):
        return
    existing = select_nodes(brain.graph, 'Decision', payload={'kind': brain_trust.RATIFICATION_KIND,
        'action_event_id': action_event.id}, limit=1)
    if existing:
        return
    window = policy_mod.get_int("brain.trust.auto_ratify_window_seconds")
    options = ["ratify", "reverse"]
    option_labels = {"ratify": "Ratify", "reverse": "Reverse"}
    question = (
        f"Operator Brain completed {str(payload.get('action') or '').replace('_', ' ')} "
        "in do-and-report mode. Ratify this safety outcome or reverse trust?")
    grant_scope = brain_trust.ratification_grant_scope(brain.graph, action_event)
    grant_offer = None
    if grant_scope is not None:
        options = [*options, "grant"]
        option_labels = {**option_labels,
                          "grant": "Ratify and grant future ratification"}
        grant_offer = {
            "scope": grant_scope,
            "expiry_seconds": brain_trust.GRANT_LIFETIME_SECONDS,
            "use_limit": brain_trust.GRANT_USE_LIMIT,
        }
        question += (
            " You may also Grant future ratification for this exact scope "
            f"(repository {grant_scope['repository_identity']}, action class "
            f"{grant_scope['action_class']}): up to {grant_offer['use_limit']} "
            "matching actions within "
            f"{grant_offer['expiry_seconds'] // 60} minutes will then be "
            "ratified automatically, with no further owner touch, until the "
            "limit, the deadline, a reversal, or a bound-contract change "
            "ends it.")
        question += ("\n\nThis grants ratification only. It does not authorize execution, "
                     "approval, merge, deployment, renewal, or wider scope.\n"
                     "All bound scope and authority restrictions:\n"
                     + json.dumps(grant_scope, sort_keys=True, indent=2))
    decision = brain.graph.put_node("Decision", {
        "kind": brain_trust.RATIFICATION_KIND,
        "repo_root": brain.repo_root,
        "title": "Review Operator Brain outcome",
        "question": question,
        "options": options,
        "option_labels": option_labels,
        **({"grant_offer": grant_offer} if grant_offer is not None else {}),
        "action_event_id": action_event.id,
        "action": payload.get("action"), "target": payload.get("target"),
        "ratification_status": "UNRATIFIED",
        "auto_ratify_window_seconds": window,
        approval_binding.BINDING_FIELD: approval_binding.issue(
            approval_binding.action_digest({
                "action_event_id": action_event.id, "action": payload.get("action"),
                "target": payload.get("target")})),
        **{key: payload[key] for key in (
            "trust_contract_version", "action_class", "trust_band",
            "repository_identity", "eligibility", "trust_snapshot",
            "authorization_mode", "ask_first",
        )},
    }, {"creator": brain.actor})
    brain.graph.put_edge(decision.id, action_event.id, "decides")
    return decision


def audit_ratification_grant_consumption(graph, decision) -> bool:
    """Replay one ratification card -- the grant's own origin card, or a
    card the grant later auto-ratified -- from append-only graph evidence
    only. True only when the origin card's owner consent, the grant's own
    consent, the exact offered scope, the candidate's own freshly re-
    derived evidence, timing, consumption order/count, and the absence of
    any disqualifying event *as of that recorded use* all check out; a
    missing or forged grant, non-owner consent, an altered scope, a
    duplicate or out-of-order consumption, or a use recorded at/after
    expiry or after a relevant reversal all refuse. A card's own later
    reversal answer is not read here -- the first (consuming) answer is
    what this replays, so an earlier valid use stays provable even after
    that later invalidation.
    """
    if decision.payload.get("kind") != brain_trust.RATIFICATION_KIND:
        return False
    answers = brain_trust._grant_answers(graph, decision)
    if not answers:
        return False
    answer = answers[0]
    choice = answer.payload.get("choice")
    if choice not in ("grant", "ratify"):
        return False
    if choice == "grant":
        grant = min((node for node in brain_trust._nodes(
            graph, "Decision", brain_trust.RATIFICATION_GRANT_KIND)
            if node.payload.get("origin_decision_id") == decision.id), key=lambda node: node.id, default=None)
    else:
        if answer.provenance.get("creator") != brain_trust.RATIFICATION_GRANT_ACTOR:
            return False
        grant = graph.get(str(answer.payload.get("grant_id") or ""))
    if (grant is None or grant.type != "Decision"
            or grant.payload.get("kind") != brain_trust.RATIFICATION_GRANT_KIND):
        return False
    # The grant's own consent chain -- owner-authorized origin Answer,
    # linked ``derived_from`` edge, exact offer digest, owner-authorized
    # grant Answer, and the fixed 3600s/10-use offer -- is the same one
    # runtime consumption requires; audit trusts none of it just because
    # the grant node exists (findings 2, 10).
    if choice == "ratify":
        use = brain_trust._grant_use_record(graph, grant, answer, decision.payload.get("action_event_id"))
        if use is None:
            return False
        cutoff = use.id
    else:
        consents = brain_trust._answers(graph, grant)
        if len(consents) != 1:
            return False
        cutoff = consents[0].id
    if not brain_trust._grant_consent_valid(graph, grant, before_id=cutoff):
        return False
    origin = graph.get(str(grant.payload.get("origin_decision_id") or ""))
    if (grant.payload.get("origin_action_event_id")
            != origin.payload.get("action_event_id")):
        return False
    if choice == "grant" and origin.id != decision.id:
        return False
    if choice == "ratify" and origin.id == decision.id:
        return False
    # The candidate's own live action-Event evidence must independently
    # re-derive to this exact scope; a copied ``grant_offer`` field on the
    # card being audited can never substitute for that (findings 1/11/12).
    if brain_trust._grant_candidate_scope(graph, decision, historical=True) != grant.payload.get("scope"):
        return False
    granted_at = brain_trust._parse_time(grant.payload.get("granted_at"))
    expires_at = brain_trust._parse_time(grant.payload.get("expires_at"))
    answered_at = brain_trust._parse_time(answer.created_at)
    if granted_at is None or expires_at is None or answered_at is None:
        return False
    # Exclusive deadline: a use recorded at (or after) the exact expiry
    # instant is already too late.
    if answered_at >= expires_at:
        return False
    # The origin card's own answer is what creates the grant, so it always
    # precedes (or ties) the grant's recorded ``granted_at``; only a
    # batch-consumed card's answer must land after the grant existed.
    if choice == "ratify" and answered_at < granted_at:
        return False
    if choice == "ratify":
        # Detect duplicate consumption (two cards, or two answers, for the
        # same action) before counting distinct actions at all: only the
        # earliest recorded answer for a given action is ever canonical,
        # and only its own historical position determines whether it fit
        # inside the fixed 10-use limit.
        consumed_at = brain_trust._parse_time(answer.payload.get("consumed_at"))
        if consumed_at is None or not granted_at <= consumed_at < expires_at:
            return False
        canonical = [(a, action) for a, action in brain_trust._grant_batch_consumption_records(graph, grant)
                     if a.id == answer.id or brain_trust._published_in_order(graph, a.id, answer.id)]
        if (len({action for _, action in canonical}) != len(canonical)
                or any(brain_trust._grant_use_record(graph, grant, a, action) is None for a, action in canonical)):
            return False
        position = next(
            (index for index, (_answer, action_event_id) in enumerate(canonical)
             if action_event_id == decision.payload.get("action_event_id")),
            None)
        if position is None or canonical[position][0].id != answer.id:
            return False
        if position >= grant.payload.get("use_limit", 0):
            return False
    if brain_trust._grant_disqualified_before(graph, grant, cutoff):
        return False
    return True
