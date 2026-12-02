"""Typed decode of the agent /missions and /decisions JSON contracts.

This mirrors the iOS Codable models (apps/ios/AgentOS/Models/Models.swift:
MissionPage, MissionSummary, Decision) and is proven against the same
captured fixtures in apps/ios/AgentOSContractTests/Fixtures. The identity
key of every row is required; every other field is optional, so payloads
written before a field existed still decode and unknown keys are ignored.
A missing identity key, a wrongly typed field, or a document of the wrong
shape raises ContractError: a decode never returns a partial or empty list
standing in for a broken response.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
from typing import Any, Optional

MISSIONS_ENDPOINT = "/missions"
DECISIONS_ENDPOINT = "/decisions"


class ContractError(ValueError):
    """A response that does not satisfy its endpoint's contract.

    `endpoint` names the route whose payload failed. `key` names the missing
    or wrongly typed key, or is None when the document itself is malformed.
    """

    def __init__(self, endpoint: str, reason: str, key: Optional[str] = None):
        self.endpoint = endpoint
        self.key = key
        self.reason = reason
        super().__init__(f"{endpoint}: {reason}")


@dataclass(frozen=True)
class MissionPagination:
    limit: Optional[int] = None
    returned: Optional[int] = None
    total: Optional[int] = None
    has_more: Optional[bool] = None
    next_cursor: Optional[str] = None
    truncated: Optional[bool] = None


@dataclass(frozen=True)
class MissionIntegrity:
    chain_healthy: Optional[bool] = None


@dataclass(frozen=True)
class MissionSummary:
    mission_id: str
    state: Optional[str] = None
    displayed_state: Optional[str] = None
    superseded_by: Optional[str] = None
    merged: Optional[bool] = None
    blocked_reason: Optional[str] = None
    goal: Optional[str] = None
    engine: Optional[str] = None
    execution_host: Optional[str] = None
    event_count: Optional[int] = None
    updated_at: Optional[str] = None

    @property
    def rendered_state(self) -> Optional[str]:
        return self.displayed_state or self.state

    @property
    def title(self) -> str:
        return self.goal or self.mission_id


@dataclass(frozen=True)
class MissionPage:
    missions: tuple[MissionSummary, ...]
    pagination: Optional[MissionPagination] = None
    integrity: Optional[MissionIntegrity] = None


@dataclass(frozen=True)
class Decision:
    decision_id: str
    mission_id: Optional[str] = None
    title: Optional[str] = None
    question: Optional[str] = None
    rationale: Optional[str] = None
    why_now: Optional[str] = None
    options: Optional[tuple[str, ...]] = None
    default_option: Optional[str] = None
    consequence_if_ignored: Optional[str] = None
    created_at: Optional[str] = None
    risk_tier: Optional[str] = None
    kind: Optional[str] = None
    mission_goal: Optional[str] = None
    option_labels: Optional[dict[str, str]] = None
    option_effects: Optional[dict[str, str]] = None
    pr_url: Optional[str] = None
    pr_number: Optional[int] = None
    repository: Optional[str] = None
    blocker: Optional[str] = None
    conflicts: Optional[tuple[str, ...]] = None
    gate_command: Optional[str] = None
    diagnostic: Optional[str] = None


def _is(value: Any, kind: type) -> bool:
    # JSON true/false must not pass as an integer.
    if kind is int and isinstance(value, bool):
        return False
    return isinstance(value, kind)


class _Row:
    """One JSON object read on behalf of an endpoint, with located errors."""

    def __init__(self, endpoint: str, where: str, value: Any):
        if not isinstance(value, dict):
            raise ContractError(endpoint, f"{where} is not an object")
        self.endpoint = endpoint
        self.where = where
        self.value = value

    def _fail(self, key: str, problem: str) -> ContractError:
        return ContractError(
            self.endpoint, f"{self.where}.{key} {problem}", key)

    def required(self, key: str, kind: type = str) -> Any:
        if self.value.get(key) is None:
            raise self._fail(key, "is missing")
        return self.optional(key, kind)

    def optional(self, key: str, kind: type = str) -> Any:
        value = self.value.get(key)
        if value is not None and not _is(value, kind):
            raise self._fail(key, f"is not {kind.__name__}")
        return value

    def strings(self, key: str) -> Optional[tuple[str, ...]]:
        values = self.optional(key, list)
        if values is None:
            return None
        if not all(isinstance(item, str) for item in values):
            raise self._fail(key, "is not a list of strings")
        return tuple(values)

    def string_map(self, key: str) -> Optional[dict[str, str]]:
        values = self.optional(key, dict)
        if values is None:
            return None
        if not all(isinstance(item, str) for item in values.values()):
            raise self._fail(key, "is not a map of strings")
        return dict(values)

    def child(self, key: str) -> Optional["_Row"]:
        if self.value.get(key) is None:
            return None
        return _Row(self.endpoint, f"{self.where}.{key}", self.value[key])


def _load(endpoint: str, payload: bytes | str) -> Any:
    try:
        return json.loads(payload)
    except (ValueError, RecursionError) as error:
        raise ContractError(endpoint, f"response is not JSON ({error})") from None


def _mission(row: _Row) -> MissionSummary:
    return MissionSummary(
        mission_id=row.required("mission_id"),
        state=row.optional("state"),
        displayed_state=row.optional("displayed_state"),
        superseded_by=row.optional("superseded_by"),
        merged=row.optional("merged", bool),
        blocked_reason=row.optional("blocked_reason"),
        goal=row.optional("goal"),
        engine=row.optional("engine"),
        execution_host=row.optional("execution_host"),
        event_count=row.optional("event_count", int),
        updated_at=row.optional("updated_at"),
    )


def _pagination(row: Optional[_Row]) -> Optional[MissionPagination]:
    if row is None:
        return None
    return MissionPagination(
        limit=row.optional("limit", int),
        returned=row.optional("returned", int),
        total=row.optional("total", int),
        has_more=row.optional("has_more", bool),
        next_cursor=row.optional("next_cursor"),
        truncated=row.optional("truncated", bool),
    )


def _integrity(row: Optional[_Row]) -> Optional[MissionIntegrity]:
    if row is None:
        return None
    return MissionIntegrity(chain_healthy=row.optional("chain_healthy", bool))


def _decision(row: _Row) -> Decision:
    return Decision(
        decision_id=row.required("decision_id"),
        mission_id=row.optional("mission_id"),
        title=row.optional("title"),
        question=row.optional("question"),
        rationale=row.optional("rationale"),
        why_now=row.optional("why_now"),
        options=row.strings("options"),
        default_option=row.optional("default"),
        consequence_if_ignored=row.optional("consequence_if_ignored"),
        created_at=row.optional("created_at"),
        risk_tier=row.optional("risk_tier"),
        kind=row.optional("kind"),
        mission_goal=row.optional("mission_goal"),
        option_labels=row.string_map("option_labels"),
        option_effects=row.string_map("option_effects"),
        pr_url=row.optional("pr_url"),
        pr_number=row.optional("pr_number", int),
        repository=row.optional("repository"),
        blocker=row.optional("blocker"),
        conflicts=row.strings("conflicts"),
        gate_command=row.optional("gate_command"),
        diagnostic=row.optional("diagnostic"),
    )


def decode_missions(payload: bytes | str) -> MissionPage:
    """Decode the `{missions, pagination, integrity}` collection envelope."""
    page = _Row(MISSIONS_ENDPOINT, "response", _load(MISSIONS_ENDPOINT, payload))
    rows = page.value.get("missions")
    if not isinstance(rows, list):
        raise ContractError(
            MISSIONS_ENDPOINT, "response.missions is not a list", "missions")
    return MissionPage(
        missions=tuple(
            _mission(_Row(MISSIONS_ENDPOINT, f"missions[{index}]", row))
            for index, row in enumerate(rows)),
        pagination=_pagination(page.child("pagination")),
        integrity=_integrity(page.child("integrity")),
    )


def decode_decisions(payload: bytes | str) -> tuple[Decision, ...]:
    """Decode the bare array of open decisions."""
    rows = _load(DECISIONS_ENDPOINT, payload)
    if not isinstance(rows, list):
        raise ContractError(DECISIONS_ENDPOINT, "response is not a list")
    return tuple(
        _decision(_Row(DECISIONS_ENDPOINT, f"decisions[{index}]", row))
        for index, row in enumerate(rows))
