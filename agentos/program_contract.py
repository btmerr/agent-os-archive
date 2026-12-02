"""Canonical, immutable declarations for one approved Program revision.

The contract in this module is deliberately declarative.  It binds already
approved child Missions and their authority and prerequisite facts, but it
does not approve, admit, launch, schedule, integrate, or cancel any Mission.
Revisions are stored as existing ``Idea`` nodes and use only asserted graph
relationships whose meanings already apply.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
import re
from typing import Any

from .brain_continuity import canonical_digest, edge_record, node_record
from .execution_contract import (
    ProtocolError,
    canonical_json_bytes,
    execution_obligation_contract,
)
from .program_continuity import Authority


SCHEMA_VERSION = "program-contract.v1"
PROGRAM_REVISION_KIND = "program.revision"
PROGRAM_REVISION_NODE_SCHEMA = 1

_DIGEST = re.compile(r"sha256:[0-9a-f]{64}\Z")
_CONTRACT_FIELDS = {
    "schema_version", "program_id", "parent_outcome", "repository",
    "shared_obligation_contract", "shared_obligation_digest", "children",
    "integration_order", "final_proof_requirements", "owner_authority",
}
_OUTCOME_FIELDS = {"node_id", "digest"}
_REPOSITORY_FIELDS = {"identity", "root", "base_strategy"}
_BASE_FIELDS = {"strategy", "branch", "commit"}
_CHILD_FIELDS = {
    "mission_id", "mission_digest", "approval_reference", "authority",
    "dependencies", "conditions", "parallel_safe_with",
}
_APPROVAL_FIELDS = {
    "decision_id", "decision_digest", "answer_id", "answer_digest",
}
_AUTHORITY_FIELDS = {
    "writable_paths", "network", "credentials", "external_mutations",
}
_REVISION_PAYLOAD_FIELDS = {
    "kind", "schema_version", "repository_identity", "repository_root",
    "contract", "contract_digest", "supersedes_revision_id",
    "execution_authority",
}


class ProgramContractError(ValueError):
    """A Program declaration or persisted revision failed closed."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


def _refuse(code: str) -> None:
    raise ProgramContractError(f"program_contract.{code}")


def _closed(value: object, fields: set[str], where: str) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        _refuse(f"{where}_invalid")
    raw = dict(value)
    missing = fields - set(raw)
    unknown = set(raw) - fields
    if missing:
        _refuse(f"{where}_missing:{sorted(missing)[0]}")
    if unknown:
        _refuse(f"{where}_unknown:{sorted(unknown)[0]}")
    return raw


def _text(value: object, where: str) -> str:
    if not isinstance(value, str) or not value.strip() or "\x00" in value:
        _refuse(f"{where}_invalid")
    return value.strip()


def _digest(value: object, where: str) -> str:
    if not isinstance(value, str) or _DIGEST.fullmatch(value) is None:
        _refuse(f"{where}_invalid")
    return value


def _sequence(value: object, where: str) -> list[object]:
    if (not isinstance(value, Sequence)
            or isinstance(value, (str, bytes, bytearray))):
        _refuse(f"{where}_invalid")
    return list(value)


def _string_set(value: object, where: str) -> list[str]:
    supplied = _sequence(value, where)
    items = [_text(item, where) for item in supplied]
    if len(items) != len(set(items)):
        _refuse(f"{where}_duplicate")
    return sorted(items)


def _authority(value: object, where: str) -> dict[str, object]:
    raw = _closed(value, _AUTHORITY_FIELDS, where)
    if type(raw["network"]) is not bool:
        _refuse(f"{where}_invalid")
    paths = _string_set(raw["writable_paths"], f"{where}_writable_paths")
    if any(Path(path).is_absolute() or ".." in Path(path).parts
           for path in paths):
        _refuse(f"{where}_invalid")
    normalized = {
        "writable_paths": paths,
        "network": raw["network"],
        "credentials": _string_set(
            raw["credentials"], f"{where}_credentials"),
        "external_mutations": _string_set(
            raw["external_mutations"], f"{where}_external_mutations"),
    }
    # The continuity boundary owns the repository's containment semantics.
    return Authority.from_mapping(normalized).to_dict()


def _same_repository(left: object, right: object) -> bool:
    try:
        return Path(str(left)).resolve() == Path(str(right)).resolve()
    except (OSError, RuntimeError, ValueError):
        return str(left) == str(right)


def _normalize_contract(raw: object) -> dict[str, object]:
    root = _closed(raw, _CONTRACT_FIELDS, "contract")
    if root["schema_version"] != SCHEMA_VERSION:
        _refuse("schema_version_invalid")
    program_id = _text(root["program_id"], "program_id")

    outcome = _closed(root["parent_outcome"], _OUTCOME_FIELDS,
                      "parent_outcome")
    parent_outcome = {
        "node_id": _text(outcome["node_id"], "parent_outcome_node_id"),
        "digest": _digest(outcome["digest"], "parent_outcome_digest"),
    }

    repository = _closed(root["repository"], _REPOSITORY_FIELDS,
                         "repository")
    base = _closed(repository["base_strategy"], _BASE_FIELDS,
                   "base_strategy")
    repo_root = str(Path(_text(repository["root"], "repository_root"))
                    .expanduser().resolve())
    normalized_repository = {
        "identity": _text(repository["identity"], "repository_identity"),
        "root": repo_root,
        "base_strategy": {
            "strategy": _text(base["strategy"], "base_strategy_strategy"),
            "branch": _text(base["branch"], "base_strategy_branch"),
            "commit": _text(base["commit"], "base_strategy_commit"),
        },
    }

    obligation = root["shared_obligation_contract"]
    if not isinstance(obligation, Mapping):
        _refuse("shared_obligation_contract_invalid")
    obligation_copy = deepcopy(dict(obligation))
    obligation_digest = _digest(
        root["shared_obligation_digest"], "shared_obligation_digest")
    if obligation_copy.get("digest") != obligation_digest:
        _refuse("shared_obligation_digest_mismatch")
    try:
        execution_obligation_contract(
            obligation_copy, goal_digest=parent_outcome["digest"])
    except ProtocolError as exc:
        _refuse(f"shared_obligation_contract_invalid:{exc}")

    supplied_children = _sequence(root["children"], "children")
    if not supplied_children:
        _refuse("children_empty")
    children: list[dict[str, object]] = []
    seen: set[str] = set()
    for value in supplied_children:
        child = _closed(value, _CHILD_FIELDS, "child")
        mission_id = _text(child["mission_id"], "child_mission_id")
        if mission_id in seen:
            _refuse(f"duplicate_child:{mission_id}")
        seen.add(mission_id)
        approval = _closed(child["approval_reference"], _APPROVAL_FIELDS,
                           "approval_reference")
        children.append({
            "mission_id": mission_id,
            "mission_digest": _digest(
                child["mission_digest"], "child_mission_digest"),
            "approval_reference": {
                "decision_id": _text(
                    approval["decision_id"], "approval_decision_id"),
                "decision_digest": _digest(
                    approval["decision_digest"], "approval_decision_digest"),
                "answer_id": _text(
                    approval["answer_id"], "approval_answer_id"),
                "answer_digest": _digest(
                    approval["answer_digest"], "approval_answer_digest"),
            },
            "authority": _authority(child["authority"], "child_authority"),
            "dependencies": _string_set(
                child["dependencies"], "child_dependencies"),
            "conditions": _string_set(child["conditions"], "child_conditions"),
            "parallel_safe_with": _string_set(
                child["parallel_safe_with"], "child_parallel_safe_with"),
        })
    children.sort(key=lambda item: str(item["mission_id"]))
    known = {str(child["mission_id"]) for child in children}
    by_id = {str(child["mission_id"]): child for child in children}
    owner_authority = _authority(root["owner_authority"], "owner_authority")
    for child in children:
        child_id = str(child["mission_id"])
        for field in ("dependencies", "parallel_safe_with"):
            references = set(child[field])
            unknown = references - known
            if unknown:
                _refuse(f"unknown_child_reference:{sorted(unknown)[0]}")
            if child_id in references:
                _refuse(f"self_child_reference:{child_id}")
        breaches = Authority.from_mapping(child["authority"]).widening_against(
            Authority.from_mapping(owner_authority))
        if breaches:
            _refuse(f"authority_widening:{child_id}:{breaches[0]}")
    for child in children:
        child_id = str(child["mission_id"])
        for peer in child["parallel_safe_with"]:
            if child_id not in by_id[str(peer)]["parallel_safe_with"]:
                _refuse(f"parallel_safety_asymmetric:{child_id}:{peer}")

    order = [_text(item, "integration_order")
             for item in _sequence(root["integration_order"],
                                   "integration_order")]
    if len(order) != len(set(order)) or set(order) != known:
        _refuse("integration_order_inconsistent")
    _require_acyclic(children)
    positions = {child_id: index for index, child_id in enumerate(order)}
    for child in children:
        if any(positions[str(dependency)] >= positions[str(child["mission_id"])]
               for dependency in child["dependencies"]):
            _refuse("integration_order_inconsistent")
    return {
        "schema_version": SCHEMA_VERSION,
        "program_id": program_id,
        "parent_outcome": parent_outcome,
        "repository": normalized_repository,
        "shared_obligation_contract": obligation_copy,
        "shared_obligation_digest": obligation_digest,
        "children": children,
        "integration_order": order,
        "final_proof_requirements": _string_set(
            root["final_proof_requirements"], "final_proof_requirements"),
        "owner_authority": owner_authority,
    }


def _require_acyclic(children: Sequence[Mapping[str, object]]) -> None:
    remaining = {
        str(child["mission_id"]): set(child["dependencies"])
        for child in children
    }
    while remaining:
        ready = sorted(key for key, dependencies in remaining.items()
                       if not dependencies)
        if not ready:
            _refuse("dependency_cycle")
        for key in ready:
            del remaining[key]
        for dependencies in remaining.values():
            dependencies.difference_update(ready)


class ProgramContract:
    """One closed v1 Program declaration with canonical bytes and digest."""

    def __init__(self, payload: Mapping[str, object]) -> None:
        self._payload = deepcopy(dict(payload))

    @classmethod
    def from_mapping(cls, raw: object) -> "ProgramContract":
        if isinstance(raw, cls):
            return raw
        return cls(_normalize_contract(raw))

    @classmethod
    def from_json(cls, data: str | bytes) -> "ProgramContract":
        import json
        raw = data.encode("utf-8") if isinstance(data, str) else data
        try:
            value = json.loads(raw)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ProgramContractError("program_contract.invalid_json") from exc
        contract = cls.from_mapping(value)
        if raw != contract.canonical_bytes():
            _refuse("noncanonical_json")
        return contract

    @property
    def digest(self) -> str:
        return canonical_digest(self._payload)

    @property
    def program_id(self) -> str:
        return str(self._payload["program_id"])

    @property
    def repository(self) -> dict[str, object]:
        return deepcopy(self._payload["repository"])

    @property
    def children(self) -> tuple[dict[str, object], ...]:
        return tuple(deepcopy(self._payload["children"]))

    def to_dict(self) -> dict[str, object]:
        return deepcopy(self._payload)

    def canonical_bytes(self) -> bytes:
        return canonical_json_bytes(self._payload)


@dataclass(frozen=True)
class ProgramRevision:
    """A verified persisted Program contract and its immutable node."""

    contract: ProgramContract
    node: dict[str, object]
    edges: tuple[dict[str, object], ...]
    supersedes_revision_id: str | None

    @property
    def node_id(self) -> str:
        return str(self.node["id"])

    @property
    def digest(self) -> str:
        return self.contract.digest

    def canonical_bytes(self) -> bytes:
        return self.contract.canonical_bytes()


def program_contract_bytes(contract: ProgramContract | Mapping) -> bytes:
    return ProgramContract.from_mapping(contract).canonical_bytes()


def program_contract_digest(contract: ProgramContract | Mapping) -> str:
    return ProgramContract.from_mapping(contract).digest


def _has_edge(graph, src: str, dst: str, edge_type: str) -> bool:
    return any(node.id == dst for _edge, node in graph.neighbors(
        src, edge_type=edge_type, direction="out", kind="asserted"))


def _repository_binding(node) -> tuple[str | None, str | None]:
    repository = node.payload.get("repository")
    if not isinstance(repository, Mapping):
        return None, None
    identity = repository.get("identity", repository.get("slug"))
    root = repository.get("root")
    return (str(identity) if identity else None,
            str(root) if root else None)


def _validate_references(graph, contract: ProgramContract) -> None:
    payload = contract.to_dict()
    parent = graph.get(payload["parent_outcome"]["node_id"])
    if parent is None or parent.type != "Idea":
        _refuse("parent_outcome_reference_invalid")
    if parent.digest != payload["parent_outcome"]["digest"]:
        _refuse("parent_outcome_digest_mismatch")
    repository = payload["repository"]
    for child in payload["children"]:
        mission = graph.get(child["mission_id"])
        if mission is None or mission.type != "Mission":
            _refuse(f"child_reference_invalid:{child['mission_id']}")
        if mission.digest != child["mission_digest"]:
            _refuse(f"child_digest_mismatch:{child['mission_id']}")
        identity, root = _repository_binding(mission)
        if identity is not None and identity != repository["identity"]:
            _refuse(f"repository_mismatch:{child['mission_id']}")
        if root is not None and not _same_repository(root, repository["root"]):
            _refuse(f"repository_mismatch:{child['mission_id']}")
        approval = child["approval_reference"]
        decision = graph.get(approval["decision_id"])
        answer = graph.get(approval["answer_id"])
        if (decision is None or decision.type != "Decision"
                or decision.digest != approval["decision_digest"]):
            _refuse(f"approval_decision_invalid:{child['mission_id']}")
        if (answer is None or answer.type != "Answer"
                or answer.digest != approval["answer_digest"]):
            _refuse(f"approval_answer_invalid:{child['mission_id']}")
        if not _has_edge(graph, decision.id, mission.id, "decides"):
            _refuse(f"approval_decides_relationship_missing:{child['mission_id']}")
        if not _has_edge(graph, answer.id, decision.id, "answers"):
            _refuse(f"approval_answers_relationship_missing:{child['mission_id']}")


def record_program_revision(
    graph, contract: ProgramContract | Mapping, *, actor: str = "agentos",
    supersedes_revision_id: str | None = None,
) -> ProgramRevision:
    """Append one Idea revision and its declarative asserted relationships."""
    parsed = ProgramContract.from_mapping(contract)
    _validate_references(graph, parsed)
    if supersedes_revision_id is not None:
        previous = reload_program_revision(graph, supersedes_revision_id)
        if previous.contract.program_id != parsed.program_id:
            _refuse("supersedes_program_mismatch")
    payload = parsed.to_dict()
    repository = payload["repository"]
    node_payload = {
        "kind": PROGRAM_REVISION_KIND,
        "schema_version": SCHEMA_VERSION,
        "repository_identity": repository["identity"],
        "repository_root": repository["root"],
        "contract": payload,
        "contract_digest": parsed.digest,
        "supersedes_revision_id": supersedes_revision_id,
        "execution_authority": {
            "approves_children": False, "launches_children": False,
            "integrates_children": False, "cancels_children": False,
        },
    }
    with graph.transaction() as tx:
        node = tx.put_node(
            "Idea", node_payload, {"creator": actor},
            schema_version=PROGRAM_REVISION_NODE_SCHEMA)
        tx.put_edge(node.id, payload["parent_outcome"]["node_id"],
                    "derived_from")
        for child in payload["children"]:
            tx.put_edge(node.id, child["mission_id"], "proposes")
        if supersedes_revision_id is not None:
            tx.put_edge(node.id, supersedes_revision_id, "supersedes")
    return reload_program_revision(
        graph, node.id, repository_identity=repository["identity"],
        repo_root=repository["root"])


def _relationship_records(graph, node_id: str) -> tuple[dict[str, object], ...]:
    records: dict[int, dict[str, object]] = {}
    for direction in ("in", "out"):
        for edge, _node in graph.neighbors(
                node_id, direction=direction, kind="asserted"):
            records[edge.id] = edge_record(edge)
    return tuple(records[key] for key in sorted(records))


def reload_program_revision(
    graph, node_id: str, *, repository_identity: str | None = None,
    repo_root: str | Path | None = None,
) -> ProgramRevision:
    """Reload a revision and verify content, repository, and relationships."""
    node = graph.get(node_id)
    if node is None or node.type != "Idea":
        _refuse("revision_node_type_invalid")
    if node.schema_version != PROGRAM_REVISION_NODE_SCHEMA:
        _refuse("revision_node_schema_invalid")
    if set(node.payload) != _REVISION_PAYLOAD_FIELDS:
        _refuse("revision_payload_fields_invalid")
    if (node.payload.get("kind") != PROGRAM_REVISION_KIND
            or node.payload.get("schema_version") != SCHEMA_VERSION):
        _refuse("revision_payload_kind_invalid")
    authority = node.payload.get("execution_authority")
    if authority != {
            "approves_children": False, "launches_children": False,
            "integrates_children": False, "cancels_children": False}:
        _refuse("revision_execution_authority_invalid")
    if not graph.verify(node.id):
        _refuse("revision_node_digest_invalid")
    contract = ProgramContract.from_mapping(node.payload.get("contract"))
    repository = contract.repository
    if node.payload.get("contract_digest") != contract.digest:
        _refuse("revision_contract_digest_mismatch")
    if (node.payload.get("repository_identity") != repository["identity"]
            or not _same_repository(
                node.payload.get("repository_root"), repository["root"])):
        _refuse("revision_repository_binding_mismatch")
    if repository_identity is not None and repository_identity != repository["identity"]:
        _refuse("revision_repository_binding_mismatch")
    if repo_root is not None and not _same_repository(repo_root, repository["root"]):
        _refuse("revision_repository_binding_mismatch")
    _validate_references(graph, contract)

    outgoing = {
        edge_type: {other.id for _edge, other in graph.neighbors(
            node.id, edge_type=edge_type, direction="out", kind="asserted")}
        for edge_type in ("derived_from", "proposes", "supersedes",
                          "decides", "answers")
    }
    payload = contract.to_dict()
    expected_supersedes = ({str(node.payload["supersedes_revision_id"])}
                           if node.payload["supersedes_revision_id"] else set())
    if outgoing["derived_from"] != {payload["parent_outcome"]["node_id"]}:
        _refuse("revision_derived_from_relationship_invalid")
    if outgoing["proposes"] != {
            str(child["mission_id"]) for child in payload["children"]}:
        _refuse("revision_proposes_relationship_invalid")
    if outgoing["supersedes"] != expected_supersedes:
        _refuse("revision_supersedes_relationship_invalid")
    if outgoing["decides"] or outgoing["answers"]:
        _refuse("revision_authority_relationship_invalid")
    return ProgramRevision(
        contract=contract, node=node_record(node),
        edges=_relationship_records(graph, node.id),
        supersedes_revision_id=node.payload["supersedes_revision_id"])


def supersession_closure(
    previous: ProgramContract | Mapping,
    current: ProgramContract | Mapping,
) -> tuple[str, ...]:
    """Changed children plus all transitive dependents, deterministically."""
    old = ProgramContract.from_mapping(previous).to_dict()
    new = ProgramContract.from_mapping(current).to_dict()
    if old["program_id"] != new["program_id"]:
        _refuse("supersedes_program_mismatch")
    old_children = {child["mission_id"]: child for child in old["children"]}
    new_children = {child["mission_id"]: child for child in new["children"]}
    all_ids = set(old_children) | set(new_children)
    program_fields = (
        "parent_outcome", "repository", "shared_obligation_contract",
        "shared_obligation_digest", "final_proof_requirements",
        "owner_authority",
    )
    if any(old[field] != new[field] for field in program_fields):
        changed = set(all_ids)
    else:
        changed = {
            child_id for child_id in all_ids
            if old_children.get(child_id) != new_children.get(child_id)
        }
        if old["integration_order"] != new["integration_order"]:
            changed.update(all_ids)
    dependents = {child_id: set() for child_id in all_ids}
    for collection in (old_children, new_children):
        for child_id, child in collection.items():
            for dependency in child["dependencies"]:
                dependents.setdefault(str(dependency), set()).add(str(child_id))
    queue = sorted(changed)
    while queue:
        dependency = queue.pop(0)
        for dependent in sorted(dependents.get(dependency, ())):
            if dependent not in changed:
                changed.add(dependent)
                queue.append(dependent)
    rank: dict[str, int] = {}
    for child_id in [*new["integration_order"], *old["integration_order"]]:
        rank.setdefault(str(child_id), len(rank))
    return tuple(sorted(changed, key=lambda item: (rank.get(item, len(rank)), item)))


def supersede_program_revision(
    graph, previous_revision_id: str,
    contract: ProgramContract | Mapping, *, actor: str = "agentos",
) -> tuple[ProgramRevision, tuple[str, ...]]:
    """Append a successor without mutating its predecessor."""
    previous = reload_program_revision(graph, previous_revision_id)
    current = ProgramContract.from_mapping(contract)
    closure = supersession_closure(previous.contract, current)
    revision = record_program_revision(
        graph, current, actor=actor,
        supersedes_revision_id=previous_revision_id)
    return revision, closure


__all__ = [
    "PROGRAM_REVISION_KIND", "ProgramContract", "ProgramContractError",
    "ProgramRevision", "SCHEMA_VERSION", "program_contract_bytes",
    "program_contract_digest", "record_program_revision",
    "reload_program_revision", "supersede_program_revision",
    "supersession_closure",
]
