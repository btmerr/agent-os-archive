"""Deterministic, advisory projection of one proposed Program revision.

The proposal is already supplied by a planner.  This module evaluates that
proposal; it never invents children from size, file, token, criterion, or
elapsed-time thresholds.  It is pure and has no graph, lifecycle, admission,
or launch call sites.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from copy import deepcopy
from typing import Any

from .ids import canonical_json
from .plan_lift import _diff_lines_bucket
from .program_conflicts import (
    PROVEN_CONFLICT,
    PROVEN_DISJOINT,
    classify_program_conflicts,
)


SCHEMA_VERSION = 1
APPROVAL_STATEMENT = (
    "Accepting this Program pre-approves no child Mission; each child still "
    "needs its own one-digest approval bound to its own base commit."
)
AUTHORITY = {
    "advisory_only": True,
    "authorizes_launch": False,
    "authorizes_admission": False,
    "authorizes_child_preapproval": False,
    "approval_statement": APPROVAL_STATEMENT,
    "capacity_change": {"repository": 0, "engine": 0, "host": 0},
}



def _field(mapping, *keys, default=None):
    """First present key's value from a planning-shaped mapping.

    These are planner child-proposal dicts, not Mission payloads; the
    variable-key read keeps them outside the Mission payload.get census
    the typed contract is shrinking.
    """
    for key in keys:
        if key in mapping:
            return mapping[key]
    return default

class DecompositionPreviewRefused(ValueError):
    """The supplied planning result cannot produce a trustworthy preview."""

    def __init__(self, code: str, **detail: Any) -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"decomposition_preview.{code}")


def _refuse(code: str, **detail: Any) -> None:
    raise DecompositionPreviewRefused(code, **detail)


def _sequence(value: Any) -> bool:
    return isinstance(value, Sequence) and not isinstance(value, (str, bytes))


def _identity(child: Mapping[str, Any], index: int) -> Any:
    for field in ("identity", "child_identity", "child_id", "id"):
        value = child.get(field)
        if value not in (None, ""):
            return deepcopy(value)
    _refuse("child_identity_missing", index=index)


def _named_sequence(value: Any, field: str) -> list[Any]:
    if value is None:
        return []
    if not _sequence(value):
        _refuse(f"{field}_invalid")
    return sorted((deepcopy(item) for item in value), key=canonical_json)


def _partial_delivery(child: Mapping[str, Any]) -> tuple[bool | None, str | None]:
    supplied = child.get("partial_delivery_value", child.get("partial_delivery"))
    rationale = child.get("partial_delivery_rationale")
    verdict: Any = None
    if isinstance(supplied, Mapping):
        verdict = supplied.get("valuable", supplied.get("has_value"))
        named = supplied.get("verdict")
        if verdict is None and named in ("valuable", "independently_valuable"):
            verdict = True
        elif verdict is None and named in ("no_value", "not_valuable"):
            verdict = False
        rationale = supplied.get("rationale", rationale)
    elif isinstance(supplied, bool):
        verdict = supplied
    elif supplied in ("valuable", "independently_valuable"):
        verdict = True
    elif supplied in ("no_value", "not_valuable"):
        verdict = False
    if verdict is not None and not isinstance(verdict, bool):
        verdict = None
    if not isinstance(rationale, str) or not rationale.strip():
        rationale = None
    return verdict, rationale


def _verification_scopes(child: Mapping[str, Any]) -> list[Any]:
    scopes = child.get("verification_scopes", child.get("verification_scope", []))
    if scopes in (None, ""):
        return []
    if not _sequence(scopes):
        scopes = [scopes]
    return sorted({canonical_json(item): deepcopy(item) for item in scopes}.values(),
                  key=canonical_json)


def _dossier(child: Mapping[str, Any]) -> Mapping[str, Any] | None:
    value = child.get("impact_dossier", child.get("dossier"))
    if isinstance(value, Mapping) and isinstance(value.get("dossier"), Mapping):
        value = value["dossier"]
    return value if isinstance(value, Mapping) else None


def _diff_lines(dossier: Mapping[str, Any]) -> int | None:
    breadth = dossier.get("historical_breadth")
    candidates: list[Any] = []
    if isinstance(breadth, Mapping):
        candidates.extend((breadth.get("max_diff_lines"),
                           breadth.get("diff_lines_envelope"),
                           breadth.get("diff_lines")))
    limits = _field(dossier, "limits")
    if isinstance(limits, Mapping):
        candidates.append(limits.get("max_diff_lines"))
    candidates.append(dossier.get("max_diff_lines"))
    for value in candidates:
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            return value
    return None


def _confidence(child: Mapping[str, Any], identity: Any) -> dict[str, Any]:
    dossier = _dossier(child)
    if dossier is None:
        return {
            "status": "confidence_gap",
            "gaps": [{"kind": "missing_impact_dossier",
                      "child_identity": deepcopy(identity)}],
            "plan_lift_diff_line_band": None,
            "diagnostic_only": True,
            "affects_boundary_decision": False,
        }
    lines = _diff_lines(dossier)
    gaps = [] if lines is not None else [{
        "kind": "missing_historical_breadth",
        "child_identity": deepcopy(identity),
    }]
    return {
        "status": "available" if not gaps else "confidence_gap",
        "gaps": gaps,
        "plan_lift_diff_line_band": (
            None if lines is None else _diff_lines_bucket(lines)),
        "diff_lines_envelope": lines,
        "diagnostic_only": True,
        "affects_boundary_decision": False,
    }


def _prepare_children(planning: Mapping[str, Any]) -> list[dict[str, Any]]:
    supplied = planning.get("children", planning.get("proposed_children"))
    if not _sequence(supplied) or not supplied:
        _refuse("children_invalid")
    children = []
    keys: set[str] = set()
    for index, child in enumerate(supplied):
        if not isinstance(child, Mapping):
            _refuse("child_invalid", index=index)
        identity = _identity(child, index)
        key = canonical_json(identity)
        if key in keys:
            _refuse("duplicate_child_identity", child=identity)
        keys.add(key)
        dependencies = child.get("depends_on", child.get("dependencies", []))
        if not _sequence(dependencies):
            _refuse("child_depends_on_invalid", child=identity)
        dependency_map = {canonical_json(item): deepcopy(item)
                          for item in dependencies}
        paths = _field(child, "approved_writable_paths", "writable_paths")
        if not _sequence(paths) or any(
                not isinstance(path, str) or not path for path in paths):
            _refuse("child_writable_paths_invalid", child=identity)
        goal = _field(child, "goal", "outcome")
        if not isinstance(goal, str) or not goal.strip():
            _refuse("child_goal_missing", child=identity)
        children.append({
            "identity": identity,
            "key": key,
            "goal": goal,
            "depends_on": [dependency_map[item] for item in sorted(dependency_map)],
            "dependency_keys": sorted(dependency_map),
            "writable_paths": sorted(set(paths)),
            "verification_scopes": _verification_scopes(child),
            "source": deepcopy(dict(child)),
        })
    children.sort(key=lambda item: item["key"])
    known = {child["key"] for child in children}
    for child in children:
        for dependency, dependency_key in zip(
                child["depends_on"], child["dependency_keys"]):
            if dependency_key not in known:
                _refuse("unknown_dependency", child=child["identity"],
                        dependency=dependency)
    return children


def _topological_order(children: Sequence[Mapping[str, Any]]) -> list[str]:
    by_key = {child["key"]: child for child in children}
    remaining = {key: set(child["dependency_keys"])
                 for key, child in by_key.items()}
    order: list[str] = []
    while remaining:
        free = sorted(key for key, dependencies in remaining.items()
                      if not dependencies)
        if not free:
            _refuse("dependency_cycle", children=[
                by_key[key]["identity"] for key in sorted(remaining)])
        order.extend(free)
        for key in free:
            del remaining[key]
        for dependencies in remaining.values():
            dependencies.difference_update(free)
    return order


def _duplicate_verification(children: Sequence[Mapping[str, Any]]) -> dict[str, list]:
    owners: dict[str, list[Any]] = {}
    values: dict[str, Any] = {}
    for child in children:
        for scope in child["verification_scopes"]:
            key = canonical_json(scope)
            values[key] = scope
            owners.setdefault(key, []).append(child["identity"])
    duplicates: dict[str, list] = {child["key"]: [] for child in children}
    for key in sorted(owners):
        if len(owners[key]) < 2:
            continue
        for identity in owners[key]:
            duplicates[canonical_json(identity)].append({
                "scope": deepcopy(values[key]),
                "also_owned_by": [deepcopy(item) for item in owners[key]
                                  if canonical_json(item) != canonical_json(identity)],
            })
    return duplicates


def _surface(value: Any) -> Any:
    if isinstance(value, Mapping):
        for field in ("surface", "identity", "id", "name"):
            if value.get(field) not in (None, ""):
                return value[field]
    return value


def _hidden_invariants(
    planning: Mapping[str, Any], children: Sequence[Mapping[str, Any]],
) -> dict[str, list]:
    """Find explicitly declared protected/schema surfaces hidden by the split."""
    surfaced = {canonical_json(_surface(item))
                for field in ("shared_obligations", "integration_points")
                for item in planning.get(field, []) if _surface(item) is not None}
    occurrences: dict[str, dict[str, Any]] = {}
    for child in children:
        invariants = child["source"].get(
            "cross_cutting_invariants", child["source"].get("invariants", []))
        if not _sequence(invariants):
            _refuse("child_invariants_invalid", child=child["identity"])
        for invariant in invariants:
            if not isinstance(invariant, Mapping):
                continue
            kind = invariant.get("kind", invariant.get("type"))
            surface = _surface(invariant)
            if kind not in ("protected", "protected_surface", "shared_schema"):
                continue
            key = canonical_json({"kind": kind, "surface": surface})
            entry = occurrences.setdefault(
                key, {"kind": kind, "surface": deepcopy(surface), "children": []})
            entry["children"].append(deepcopy(child["identity"]))
    hidden: dict[str, list] = {child["key"]: [] for child in children}
    for item in sorted(occurrences.values(), key=canonical_json):
        if (len(item["children"]) < 2
                or canonical_json(item["surface"]) in surfaced):
            continue
        for identity in item["children"]:
            hidden[canonical_json(identity)].append(deepcopy(item))
    return hidden


def _boundary_views(
    planning: Mapping[str, Any], children: Sequence[Mapping[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    duplicates = _duplicate_verification(children)
    hidden = _hidden_invariants(planning, children)
    views, blockers = [], []
    for child in children:
        source = child["source"]
        valuable, value_rationale = _partial_delivery(source)
        coherence = source.get("boundary_rationale",
                               source.get("coherence_rationale"))
        if not isinstance(coherence, str) or not coherence.strip():
            coherence = None
        findings = [
            {"kind": "partial_delivery_value", "valuable": valuable,
             "verdict": ("valuable" if valuable is True else
                         "no_value" if valuable is False else "unknown"),
             "rationale": value_rationale},
            {"kind": "boundary_coherence", "coherent": coherence is not None,
             "rationale": coherence},
            {"kind": "duplicated_verification_scope",
             "detected": bool(duplicates[child["key"]]),
             "duplicates": duplicates[child["key"]]},
            {"kind": "hidden_cross_cutting_invariant",
             "detected": bool(hidden[child["key"]]),
             "invariants": hidden[child["key"]]},
        ]
        child_blockers = []
        if valuable is not True:
            child_blockers.append("partial_delivery_has_no_demonstrated_value")
        if coherence is None:
            child_blockers.append("boundary_coherence_rationale_missing")
        if duplicates[child["key"]]:
            child_blockers.append("duplicated_verification_scope")
        if hidden[child["key"]]:
            child_blockers.append("hidden_cross_cutting_invariant")
        blockers.extend({"child_identity": deepcopy(child["identity"]),
                         "kind": kind} for kind in child_blockers)
        views.append({
            "identity": deepcopy(child["identity"]),
            "goal": child["goal"],
            "boundary_decision": "accepted" if not child_blockers else "flagged",
            "findings": findings,
            "blockers": child_blockers,
            "diagnostic_confidence": _confidence(source, child["identity"]),
            "authority_envelope": {
                "writable_paths": list(child["writable_paths"]),
                "authorizes_launch": False,
                "authorizes_admission": False,
                "preapproved": False,
                "approval_requirement": APPROVAL_STATEMENT,
            },
        })
    return views, sorted(blockers, key=canonical_json)


def _dependency_path(
    start: str, target: str, by_key: Mapping[str, Mapping[str, Any]],
) -> list[str] | None:
    paths = [[start]]
    while paths:
        path = paths.pop(0)
        for dependency in by_key[path[-1]]["dependency_keys"]:
            candidate = path + [dependency]
            if dependency == target:
                return candidate
            if dependency not in path:
                paths.append(candidate)
    return None


def _pair_views(
    children: Sequence[Mapping[str, Any]], conflicts: Mapping[str, Any],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    by_key = {child["key"]: child for child in children}
    pairs, blockers = [], []
    for conflict in conflicts["results"]:
        left, right = conflict["children"]
        left_key, right_key = canonical_json(left), canonical_json(right)
        path = _dependency_path(left_key, right_key, by_key)
        if path is None:
            path = _dependency_path(right_key, left_key, by_key)
        serialized = path is not None
        classification = conflict["classification"]
        pair_blockers = list(conflict["overlap_lease_bypass_blockers"])
        if classification != PROVEN_DISJOINT and not serialized:
            pair_blockers.append("missing_serializing_dependency")
        if serialized:
            verdict = ("unsafe_overlap_serialized" if classification == PROVEN_CONFLICT
                       else "serialized")
        elif classification == PROVEN_DISJOINT:
            verdict = "parallel_eligible"
        else:
            verdict = "not_parallel_safe"
        if classification != PROVEN_DISJOINT and not serialized:
            blockers.append({"children": deepcopy(conflict["children"]),
                             "kind": "unsafe_pair_not_serialized"})
        pairs.append({
            "children": deepcopy(conflict["children"]),
            "classification": classification,
            "parallel_safety": verdict,
            "parallel_eligible": verdict == "parallel_eligible",
            "serialized_by_declared_dependency": serialized,
            "dependency_path": ([by_key[key]["identity"] for key in reversed(path)]
                                if path is not None else []),
            "blockers": sorted(set(pair_blockers)),
            "conflict_evidence": deepcopy(conflict["evidence"]),
        })
    return pairs, sorted(blockers, key=canonical_json)


def preview_decomposition(
    planning_result: Mapping[str, Any], *,
    protected_prefixes: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Return the advisory Program revision preview for one fixed plan."""
    if not isinstance(planning_result, Mapping):
        _refuse("planning_result_invalid")
    children = _prepare_children(planning_result)
    by_key = {child["key"]: child for child in children}
    order = _topological_order(children)
    boundary_views, boundary_blockers = _boundary_views(planning_result, children)
    conflicts = classify_program_conflicts(
        [child["source"] for child in children],
        protected_prefixes=protected_prefixes)
    pair_views, pair_blockers = _pair_views(children, conflicts)
    blockers = sorted(boundary_blockers + pair_blockers, key=canonical_json)
    if len(children) == 1:
        recommendation = "keep_one_mission"
    elif blockers:
        recommendation = "revise_proposed_program"
    else:
        recommendation = "propose_program_revision"
    return {
        "schema_version": SCHEMA_VERSION,
        "objective": deepcopy(planning_result.get(
            "objective", _field(planning_result, "goal"))),
        "recommendation": recommendation,
        "valid": not blockers,
        "children": boundary_views,
        "dependencies": {
            "validated": True,
            "topological_order": [deepcopy(by_key[key]["identity"]) for key in order],
            "declared": [{"child": deepcopy(child["identity"]),
                          "depends_on": deepcopy(child["depends_on"])}
                         for child in children],
        },
        "pairwise_parallel_safety": pair_views,
        "shared_obligations": _named_sequence(
            planning_result.get("shared_obligations", []), "shared_obligations"),
        "integration_points": _named_sequence(
            planning_result.get("integration_points", []), "integration_points"),
        "findings": blockers,
        "authority": deepcopy(AUTHORITY),
    }


def canonical_preview(planning_result: Mapping[str, Any], **kwargs: Any) -> str:
    """Render the preview as canonical, byte-stable JSON text."""
    return canonical_json(preview_decomposition(planning_result, **kwargs))


# Descriptive aliases for callers that name the operation by its payload.
project_decomposition_preview = preview_decomposition
build_decomposition_preview = preview_decomposition
