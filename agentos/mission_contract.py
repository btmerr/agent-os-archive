"""Frozen, typed boundary for reading canonical and historical Missions.

Validation deliberately remains owned by :mod:`agentos.mission`.  This
module gives readers one parse boundary, explicit compatibility adapters,
and a lossless serializer without creating a second enforcement surface.
"""

from __future__ import annotations

import copy
from collections.abc import Mapping
from dataclasses import dataclass, field
import json
from types import MappingProxyType
from typing import Literal, Mapping, TypeAlias, cast

from .ids import content_digest
from .mission import ENGINE_MIX_MODES, compile_mission_obligations, validate_mission_payload
from .roles import snapshot_role
from .transitions import STATES


MissionState = Literal[
    "DRAFT", "PLANNING", "SPEC_READY", "APPROVED", "RUNNING",
    "VERIFYING", "REVIEWING", "WAITING", "DRAFT_READY", "MERGED",
    "ALREADY_SATISFIED", "FAILED", "RECOVERY_REQUIRED", "CANCELLED",
    "RECOMPOSE_BLOCKED",
]
EngineMixMode = Literal["auto", "auto_fallback", "explicit"]
ReviewMode = Literal["auto", "explicit"]
ExecutionRolePhase = Literal["execution"]

MISSION_STATES = frozenset({"DRAFT", "PLANNING", *STATES})


def _freeze(value: object) -> object:
    if isinstance(value, dict):
        return MappingProxyType({str(key): _freeze(item) for key, item in value.items()})
    if isinstance(value, list):
        return tuple(_freeze(item) for item in value)
    return value


def _mapping(value: object) -> Mapping[str, object]:
    return cast(Mapping[str, object], _freeze(value if isinstance(value, dict) else {}))


def _string(value: object) -> str:
    return value if isinstance(value, str) else ""


def _optional_string(value: object) -> str | None:
    return value if isinstance(value, str) else None


def _integer(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _strings(value: object) -> tuple[str, ...]:
    return tuple(item for item in value if isinstance(item, str)) \
        if isinstance(value, list) else ()


def _commands(value: object) -> tuple[tuple[object, ...], ...]:
    return tuple(tuple(command) for command in value if isinstance(command, list)) \
        if isinstance(value, list) else ()


@dataclass(frozen=True)
class RepositoryContract:
    root: str
    base_branch: str
    base_commit: str
    slug: str | None
    values: Mapping[str, object]


@dataclass(frozen=True)
class LimitsContract:
    timeout_seconds: int | None
    max_files: int | None
    max_diff_lines: int | None
    values: Mapping[str, object]


@dataclass(frozen=True)
class DeliveryContract:
    title: str
    base_branch: str | None
    requires_human: bool | None
    values: Mapping[str, object]


@dataclass(frozen=True)
class ExecutionRoleContract:
    id: str
    phase: ExecutionRolePhase
    version: str
    label: str
    description: str
    instructions: str
    digest: str


@dataclass(frozen=True)
class RouteChoiceContract:
    executor: str | None
    planning_effort: str | None
    reviewer_tier: str | None


@dataclass(frozen=True)
class RouteOverridesContract:
    executor: bool | None
    planning_effort: bool | None
    reviewer_tier: bool | None


@dataclass(frozen=True)
class RoutingContract:
    risk_tier: str | None
    size: str | None
    recommended: RouteChoiceContract
    selected: RouteChoiceContract
    overrides: RouteOverridesContract
    values: Mapping[str, object]


@dataclass(frozen=True)
class EngineMixContract:
    planning: str | None
    execution: str | None
    execution_mode: EngineMixMode | None
    execution_fallback_reason: str | None
    review: str | None
    review_mode: ReviewMode | None


@dataclass(frozen=True)
class LiveProbeRetirementContract:
    mission_id: str
    criterion: str
    probe_digest: str
    reason: str


@dataclass(frozen=True)
class MissionContract:
    goal: str
    outcome: str
    why: str
    included_scope: tuple[str, ...]
    excluded_scope: tuple[str, ...]
    writable_paths: tuple[str, ...]
    repository: RepositoryContract
    verification_commands: tuple[tuple[object, ...], ...]
    network: bool | None
    engine: str | None
    limits: LimitsContract
    delivery: DeliveryContract
    success_criteria: tuple[str, ...]
    criteria_coverage: tuple[tuple[str, ...], ...]
    retires_live_probes: tuple[LiveProbeRetirementContract, ...]
    execution_role: ExecutionRoleContract | None
    routing: RoutingContract
    routing_decision: Mapping[str, object] | None
    engine_mix: EngineMixContract
    obligation_contract: Mapping[str, object] | None
    authority_envelope: Mapping[str, object] | None
    state: MissionState | None
    best_of_n: bool | None
    values: Mapping[str, object]
    mission_digest: str = field(compare=False)
    adapter_names: tuple[str, ...] = field(compare=False)
    _source_json: str = field(compare=False, repr=False)

    def to_payload(self) -> dict[str, object]:
        """Return the exact pre-adaptation payload bound by the digest."""
        return cast(dict[str, object], json.loads(self._source_json))


@dataclass(frozen=True)
class AdaptedMissionPayload:
    tag: Literal["adapted"]
    payload: dict[str, object]
    adapter_names: tuple[str, ...]

    @property
    def kind(self) -> str:
        return self.tag


@dataclass(frozen=True)
class AdapterRefusal:
    tag: Literal["refused"]
    problem: str

    @property
    def kind(self) -> str:
        return self.tag


AdapterResult: TypeAlias = AdaptedMissionPayload | AdapterRefusal


@dataclass(frozen=True)
class ParsedMission:
    tag: Literal["parsed"]
    contract: MissionContract

    @property
    def kind(self) -> str:
        return self.tag


@dataclass(frozen=True)
class MissionRejection:
    tag: Literal["rejected"]
    problems: tuple[str, ...]
    contract: MissionContract

    @property
    def kind(self) -> str:
        return self.tag


ParseResult: TypeAlias = ParsedMission | MissionRejection


def adapt_epoch_before_execution_role(payload: dict[str, object]) -> None:
    """Epoch adapter for Missions recorded before role snapshots."""
    payload["execution_role"] = snapshot_role(phase="execution")


def adapt_epoch_before_routing_decision(payload: dict[str, object]) -> None:
    """Epoch adapter for Missions whose routing snapshot was authoritative."""
    payload["routing_decision"] = None


def adapt_epoch_before_criteria_coverage(payload: dict[str, object]) -> None:
    """Epoch adapter for Missions recorded before command/criterion links."""
    commands = payload["verification_commands"] \
        if isinstance(payload.get("verification_commands"), list) else []
    payload["criteria_coverage"] = [[] for _ in commands]


def adapt_epoch_before_obligation_contract(payload: dict[str, object]) -> None:
    """Epoch adapter for Missions recorded before obligation compilation."""
    compile_mission_obligations(payload)


def adapt_mission_payload(payload: object) -> AdapterResult:
    """Adapt recognized historical epochs to the current in-memory shape."""
    if not isinstance(payload, dict):
        return AdapterRefusal("refused", "unrecognized_shape:not_mapping")
    adapted = copy.deepcopy(payload)
    adapters: list[str] = []
    epochs = (
        ("execution_role", adapt_epoch_before_execution_role),
        ("routing_decision", adapt_epoch_before_routing_decision),
        ("criteria_coverage", adapt_epoch_before_criteria_coverage),
        ("obligation_contract", adapt_epoch_before_obligation_contract),
    )
    for field, adapter in epochs:
        if field not in adapted:
            adapter(adapted)
            adapters.append(adapter.__name__)
    return AdaptedMissionPayload("adapted", adapted, tuple(adapters))


def _choice(value: object) -> RouteChoiceContract:
    item = value if isinstance(value, dict) else {}
    return RouteChoiceContract(
        _optional_string(item.get("executor")),
        _optional_string(item.get("planning_effort")),
        _optional_string(item.get("reviewer_tier")),
    )


def _overrides(value: object) -> RouteOverridesContract:
    item = value if isinstance(value, dict) else {}
    boolean = lambda name: item.get(name) if type(item.get(name)) is bool else None
    return RouteOverridesContract(
        boolean("executor"), boolean("planning_effort"), boolean("reviewer_tier"))


def _build_contract(
    current: dict[str, object], source: dict[str, object],
    adapter_names: tuple[str, ...],
) -> MissionContract:
    repository = current["repository"] if isinstance(current.get("repository"), dict) else {}
    limits = current["limits"] if isinstance(current.get("limits"), dict) else {}
    delivery = current["delivery"] if isinstance(current.get("delivery"), dict) else {}
    routing = current["routing"] if isinstance(current.get("routing"), dict) else {}
    mix = current["engine_mix"] if isinstance(current.get("engine_mix"), dict) else {}
    role_value = current.get("execution_role")
    role = role_value if isinstance(role_value, dict) else None
    coverage_value = current.get("criteria_coverage")
    coverage = tuple(
        tuple(item for item in entry if isinstance(item, str))
        for entry in coverage_value if isinstance(entry, list)
    ) if isinstance(coverage_value, list) else ()
    state_value = current.get("state")
    state = cast(MissionState, state_value) if state_value in MISSION_STATES else None
    execution_mode = mix.get("execution_mode")
    review_mode = mix.get("review_mode")
    routing_decision = current.get("routing_decision")
    obligations = current.get("obligation_contract")
    authority = current.get("authority_envelope")
    source_json = json.dumps(source, sort_keys=True, separators=(",", ":"),
                             ensure_ascii=False)
    return MissionContract(
        goal=_string(current.get("goal")), outcome=_string(current.get("outcome")),
        why=_string(current.get("why")),
        included_scope=_strings(current.get("included_scope")),
        excluded_scope=_strings(current.get("excluded_scope")),
        writable_paths=_strings(current.get("writable_paths")),
        repository=RepositoryContract(
            _string(repository.get("root")), _string(repository.get("base_branch")),
            _string(repository.get("base_commit")), _optional_string(repository.get("slug")),
            _mapping(repository)),
        verification_commands=_commands(current.get("verification_commands")),
        network=current.get("network") if type(current.get("network")) is bool else None,
        engine=_optional_string(current.get("engine")),
        limits=LimitsContract(
            _integer(limits.get("timeout_seconds")), _integer(limits.get("max_files")),
            _integer(limits.get("max_diff_lines")), _mapping(limits)),
        delivery=DeliveryContract(
            _string(delivery.get("title")), _optional_string(delivery.get("base_branch")),
            delivery.get("requires_human") if type(delivery.get("requires_human")) is bool else None,
            _mapping(delivery)),
        success_criteria=_strings(current.get("success_criteria")),
        criteria_coverage=coverage,
        retires_live_probes=_retirements(current.get("retires_live_probes")),
        execution_role=(ExecutionRoleContract(
            _string(role.get("id")), cast(ExecutionRolePhase, role.get("phase")),
            _string(role.get("version")), _string(role.get("label")),
            _string(role.get("description")), _string(role.get("instructions")),
            _string(role.get("digest"))) if role is not None else None),
        routing=RoutingContract(
            _optional_string(routing.get("risk_tier")),
            _optional_string(routing.get("size")), _choice(routing.get("recommended")),
            _choice(routing.get("selected")), _overrides(routing.get("overrides")),
            _mapping(routing)),
        routing_decision=_mapping(routing_decision) if isinstance(routing_decision, dict) else None,
        engine_mix=EngineMixContract(
            _optional_string(mix.get("planning")), _optional_string(mix.get("execution")),
            cast(EngineMixMode, execution_mode) if execution_mode in ENGINE_MIX_MODES else None,
            _optional_string(mix.get("execution_fallback_reason")),
            _optional_string(mix.get("review")),
            cast(ReviewMode, review_mode) if review_mode in ("auto", "explicit") else None),
        obligation_contract=_mapping(obligations) if isinstance(obligations, dict) else None,
        authority_envelope=_mapping(authority) if isinstance(authority, dict) else None,
        state=state,
        best_of_n=current.get("best_of_n") if type(current.get("best_of_n")) is bool else None,
        values=_mapping(current), mission_digest=content_digest(source),
        adapter_names=adapter_names, _source_json=source_json,
    )


def _retirements(value: object) -> tuple[LiveProbeRetirementContract, ...]:
    return tuple(LiveProbeRetirementContract(
        _string(item.get("mission_id")), _string(item.get("criterion")),
        _string(item.get("probe_digest")), _string(item.get("reason")))
        for item in value if isinstance(item, dict)) if isinstance(value, list) else ()


def _deep_plain(value: object) -> object:
    """JSON-shaped deep copy tolerant of Mapping views.

    Service-level payloads can carry ``MappingProxyType`` (and tuples) that
    ``copy.deepcopy`` cannot pickle; persisted payloads are plain JSON. Both
    normalize to dict/list/scalars here without changing content.
    """
    if isinstance(value, Mapping):
        return {key: _deep_plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_deep_plain(item) for item in value]
    return value


def parse_mission_payload(payload: object) -> ParseResult:
    """Validate once and return a tagged frozen contract or named rejection."""
    if not isinstance(payload, dict):
        empty: dict[str, object] = {}
        adapted = adapt_mission_payload(empty)
        assert isinstance(adapted, AdaptedMissionPayload)
        contract = _build_contract(adapted.payload, empty, adapted.adapter_names)
        return MissionRejection("rejected", ("invalid:payload",), contract)
    payload = _deep_plain(payload)
    assert isinstance(payload, dict)
    source = copy.deepcopy(payload)
    validation_input = copy.deepcopy(payload)
    problems = validate_mission_payload(validation_input)
    state = payload.get("state")
    if state is not None and state not in MISSION_STATES:
        problems.append("invalid:state")
    adapted = adapt_mission_payload(payload)
    if isinstance(adapted, AdapterRefusal):
        contract = _build_contract({}, source, ())
        return MissionRejection("rejected", (adapted.problem,), contract)
    contract = _build_contract(adapted.payload, source, adapted.adapter_names)
    if problems:
        return MissionRejection("rejected", tuple(problems), contract)
    return ParsedMission("parsed", contract)


def mission_contract(payload: object) -> MissionContract:
    """Return the frozen snapshot from either parse-result tag."""
    return parse_mission_payload(payload).contract


def serialize_mission_payload(value: MissionContract | ParsedMission) -> dict[str, object]:
    """Serialize without leaking compatibility fields into the bound payload."""
    contract = value.contract if isinstance(value, ParsedMission) else value
    payload = contract.to_payload()
    if content_digest(payload) != contract.mission_digest:
        raise ValueError("mission_contract.digest_mismatch")
    return payload


__all__ = [
    "AdaptedMissionPayload", "AdapterRefusal", "AdapterResult",
    "DeliveryContract", "EngineMixContract", "EngineMixMode",
    "ExecutionRoleContract", "ExecutionRolePhase", "LimitsContract",
    "LiveProbeRetirementContract",
    "MISSION_STATES", "MissionContract", "MissionRejection", "MissionState",
    "ParseResult", "ParsedMission", "RepositoryContract", "RoutingContract",
    "adapt_epoch_before_criteria_coverage",
    "adapt_epoch_before_execution_role", "adapt_epoch_before_obligation_contract",
    "adapt_epoch_before_routing_decision", "adapt_mission_payload",
    "mission_contract", "parse_mission_payload", "serialize_mission_payload",
]
