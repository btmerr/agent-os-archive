"""Pure, advisory conflict classification for Program child candidates.

This module deliberately has no admission or integration call sites.  Its
results describe evidence; they neither grant an overlap lease nor change any
capacity.  A consumer must still compose the exact child heads and verify the
combined candidate.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from copy import deepcopy
from itertools import combinations
from typing import Any

from .admission import AdmissionController
from .ids import canonical_json


PROVEN_DISJOINT = "proven_disjoint"
PROVEN_CONFLICT = "proven_conflict"
UNKNOWN = "unknown"

COMBINED_CANDIDATE_REQUIREMENT = {
    "exact_head_composition_required": True,
    "verification_required": True,
}

_BINDING_FIELDS = ("repository_identity", "base_commit", "tree_digest")
_BINDING_ALIASES = {
    "repository_identity": ("repository_identity", "identity", "repository_id", "slug"),
    "base_commit": ("base_commit", "base", "commit"),
    "tree_digest": ("tree_digest", "tree"),
}
_FACT_SPECS = {
    "symbols": {
        "aliases": ("symbols", "changed_symbols", "affected_symbols"),
        "identity": ("qualified_name", "symbol", "name"),
        "layers": ("source_consumers",),
    },
    "transitive_consumers": {
        "aliases": ("transitive_consumers", "consumers", "affected_consumers"),
        "identity": ("path", "consumer", "qualified_name"),
        "layers": ("source_consumers",),
    },
    "generated_outputs": {
        "aliases": ("generated_outputs", "generated_file_effects", "generated_files"),
        "identity": ("path", "output", "generated_path", "target"),
        "layers": ("source_consumers", "provenance_impact"),
    },
    "migrations": {
        "aliases": ("migrations", "schema_migrations", "migration_effects"),
        "identity": ("migration_id", "id", "path", "name"),
        "layers": ("source_consumers", "provenance_impact"),
    },
    "public_contracts": {
        "aliases": ("public_contracts", "public_interfaces", "contracts"),
        "identity": ("qualified_name", "contract", "interface", "endpoint", "path", "name"),
        "layers": ("source_consumers",),
    },
    "runtime_state": {
        "aliases": ("runtime_state", "runtime_state_effects", "state_resources"),
        "identity": ("key", "resource", "store", "state", "path", "name"),
        "layers": ("source_consumers", "provenance_impact"),
    },
    "tests": {
        "aliases": ("tests", "affected_tests", "test_consumers"),
        "identity": ("test", "test_path", "path", "name"),
        "layers": ("test_coverage",),
    },
}


def _sequence(value: Any) -> bool:
    return isinstance(value, Sequence) and not isinstance(value, (str, bytes))


def _identity(child: Mapping[str, Any]) -> Any:
    for key in ("identity", "child_identity", "child_id", "id"):
        if key in child and child[key] not in (None, ""):
            return deepcopy(child[key])
    raise ValueError("program_conflicts.child_identity_missing")


def _binding_value(binding: Mapping[str, Any], field: str) -> Any:
    for name in _BINDING_ALIASES[field]:
        value = binding.get(name)
        if value not in (None, ""):
            return value
    repository = binding.get("repository")
    if isinstance(repository, Mapping):
        for name in _BINDING_ALIASES[field]:
            value = repository.get(name)
            if value not in (None, ""):
                return value
    return None


def _binding(child: Mapping[str, Any]) -> Any:
    value = child.get("repository_binding", child.get("repository"))
    return deepcopy(value)


def _paths(child: Mapping[str, Any]) -> Any:
    value = child.get("approved_writable_paths", child.get("writable_paths"))
    return deepcopy(value)


def _dossier(child: Mapping[str, Any]) -> Any:
    value = child.get("impact_dossier", child.get("dossier"))
    if isinstance(value, Mapping) and isinstance(value.get("dossier"), Mapping):
        value = value["dossier"]
    return deepcopy(value)


def _gap(identity: Any, kind: str, **detail: Any) -> dict[str, Any]:
    return {"child_identity": deepcopy(identity), "kind": kind, **detail}


def _walk_mappings(value: Any, location: str = "dossier"):
    if not isinstance(value, Mapping):
        return
    yield location, value
    for key, item in sorted(value.items(), key=lambda pair: str(pair[0])):
        if isinstance(item, Mapping):
            yield from _walk_mappings(item, f"{location}.{key}")


def _evidence_gaps(identity: Any, binding: Any, paths: Any, dossier: Any) -> list[dict[str, Any]]:
    gaps: list[dict[str, Any]] = []
    if not _sequence(paths) or not paths:
        gaps.append(_gap(identity, "empty_writable_scope", supplied=paths))
    elif any(not isinstance(path, str) or not path.strip() for path in paths):
        gaps.append(_gap(identity, "ambiguous_writable_scope", supplied=paths))

    if not isinstance(binding, Mapping):
        gaps.append(_gap(identity, "missing_repository_binding", supplied=binding))
        expected_binding: dict[str, Any] = {}
    else:
        expected_binding = {
            field: _binding_value(binding, field) for field in _BINDING_FIELDS
        }
        for field, value in expected_binding.items():
            if value is None:
                gaps.append(_gap(identity, "missing_repository_binding_fact", field=field))

    if not isinstance(dossier, Mapping):
        gaps.append(_gap(identity, "missing_impact_dossier", supplied=dossier))
        return gaps

    status = str(dossier.get("status") or "").lower()
    if dossier.get("stale") is True or dossier.get("current") is False or status in {
            "stale", "refused", "expired"}:
        gaps.append(_gap(identity, "stale_impact_dossier", status=status or None))

    dossier_binding = dossier.get("binding")
    if not isinstance(dossier_binding, Mapping):
        gaps.append(_gap(identity, "missing_dossier_binding", supplied=dossier_binding))
    else:
        for field in _BINDING_FIELDS:
            expected = expected_binding.get(field)
            actual = _binding_value(dossier_binding, field)
            if actual is None:
                gaps.append(_gap(identity, "missing_dossier_binding_fact", field=field))
            elif expected is not None and actual != expected:
                gaps.append(_gap(
                    identity, "stale_dossier_binding", field=field,
                    expected=deepcopy(expected), actual=deepcopy(actual)))

    for location, value in _walk_mappings(dossier):
        if value.get("truncated") is True:
            gaps.append(_gap(
                identity, "truncated_evidence", location=location,
                truncation=deepcopy(value.get("truncation"))))
        for key in ("unsupported_languages", "unsupported_regions", "unsupported"):
            unsupported = value.get(key)
            if unsupported:
                gaps.append(_gap(
                    identity, "unsupported_evidence", location=f"{location}.{key}",
                    facts=deepcopy(unsupported)))
        for key in ("ambiguous_facts", "ambiguities", "ambiguous_evidence"):
            ambiguous = value.get(key)
            if ambiguous:
                gaps.append(_gap(
                    identity, "ambiguous_evidence", location=f"{location}.{key}",
                    facts=deepcopy(ambiguous)))

    return gaps


def _fact_containers(dossier: Mapping[str, Any], layers: Sequence[str]):
    facts = dossier.get("facts")
    if isinstance(facts, Mapping):
        yield "dossier.facts", facts
    impact_facts = dossier.get("impact_facts")
    if isinstance(impact_facts, Mapping):
        yield "dossier.impact_facts", impact_facts
    dossier_layers = dossier.get("layers")
    if not isinstance(dossier_layers, Mapping):
        return
    for layer_name in layers:
        layer = dossier_layers.get(layer_name)
        if not isinstance(layer, Mapping):
            continue
        layer_facts = layer.get("facts")
        if isinstance(layer_facts, Mapping):
            yield f"dossier.layers.{layer_name}.facts", layer_facts


def _category_facts(
    identity: Any, dossier: Mapping[str, Any], category: str,
) -> tuple[list[Any], list[dict[str, Any]]]:
    spec = _FACT_SPECS[category]
    found = False
    facts: list[Any] = []
    locations: list[str] = []
    for location, container in _fact_containers(dossier, spec["layers"]):
        for alias in spec["aliases"]:
            if alias not in container:
                continue
            found = True
            locations.append(f"{location}.{alias}")
            value = container[alias]
            if not _sequence(value):
                return [], [_gap(
                    identity, "ambiguous_impact_fact", category=category,
                    location=locations[-1], supplied=deepcopy(value))]
            facts.extend(deepcopy(list(value)))
            break
    if not found:
        return [], [_gap(identity, "missing_impact_facts", category=category)]
    return sorted(facts, key=canonical_json), []


def _fact_identity(category: str, fact: Any) -> Any:
    if isinstance(fact, str) and fact:
        return fact
    if not isinstance(fact, Mapping):
        return None
    for key in _FACT_SPECS[category]["identity"]:
        value = fact.get(key)
        if value not in (None, ""):
            if category == "symbols" and key == "name" and fact.get("module"):
                return f"{fact['module']}.{value}"
            return value
    return None


def _fact_index(
    identity: Any, category: str, facts: Sequence[Any],
) -> tuple[dict[str, list[Any]], list[dict[str, Any]]]:
    indexed: dict[str, list[Any]] = {}
    gaps = []
    for fact in facts:
        value = _fact_identity(category, fact)
        if value is None:
            gaps.append(_gap(
                identity, "ambiguous_impact_fact", category=category,
                fact=deepcopy(fact), reason="missing stable fact identity"))
            continue
        key = canonical_json(value)
        indexed.setdefault(key, []).append(fact)
    return indexed, gaps


def _path_overlap(left: str, right: str) -> bool:
    a, b = left.rstrip("/"), right.rstrip("/")
    return a == b or a.startswith(b + "/") or b.startswith(a + "/")


def _path_matches(left_identity: Any, left: Sequence[str], right_identity: Any,
                  right: Sequence[str]) -> list[dict[str, Any]]:
    matches = []
    for left_path in sorted(left):
        for right_path in sorted(right):
            if _path_overlap(left_path, right_path):
                matches.append({
                    "kind": "writable_paths", "identity": left_path if left_path == right_path else {
                        "left_path": left_path, "right_path": right_path},
                    "left": {"child_identity": deepcopy(left_identity), "fact": left_path},
                    "right": {"child_identity": deepcopy(right_identity), "fact": right_path},
                })
    return matches


def _fact_matches(left: dict[str, Any], right: dict[str, Any]) -> list[dict[str, Any]]:
    matches = []
    for category in _FACT_SPECS:
        left_index, _ = _fact_index(left["identity"], category, left["facts"][category])
        right_index, _ = _fact_index(right["identity"], category, right["facts"][category])
        for key in sorted(set(left_index) & set(right_index)):
            for left_fact in left_index[key]:
                for right_fact in right_index[key]:
                    matches.append({
                        "kind": category,
                        "identity": deepcopy(_fact_identity(category, left_fact)),
                        "left": {"child_identity": deepcopy(left["identity"]),
                                 "fact": deepcopy(left_fact)},
                        "right": {"child_identity": deepcopy(right["identity"]),
                                  "fact": deepcopy(right_fact)},
                    })
    return sorted(matches, key=canonical_json)


def _touches_protected(paths: Any, protected_prefixes: Sequence[str]) -> bool:
    if not _sequence(paths):
        return False
    return any(_path_overlap(path, prefix) for path in paths
               if isinstance(path, str) for prefix in protected_prefixes)


def _prepare_child(child: Mapping[str, Any]) -> dict[str, Any]:
    identity = _identity(child)
    binding = _binding(child)
    paths = _paths(child)
    dossier = _dossier(child)
    gaps = _evidence_gaps(identity, binding, paths, dossier)
    facts: dict[str, list[Any]] = {category: [] for category in _FACT_SPECS}
    if isinstance(dossier, Mapping):
        for category in _FACT_SPECS:
            facts[category], category_gaps = _category_facts(identity, dossier, category)
            gaps.extend(category_gaps)
            _, identity_gaps = _fact_index(identity, category, facts[category])
            gaps.extend(identity_gaps)
    return {
        "identity": identity, "binding": binding, "paths": paths,
        "facts": facts, "gaps": sorted(gaps, key=canonical_json),
    }


def _pair_binding_gaps(left: dict[str, Any], right: dict[str, Any]) -> list[dict[str, Any]]:
    if not isinstance(left["binding"], Mapping) or not isinstance(right["binding"], Mapping):
        return []
    gaps = []
    for field in _BINDING_FIELDS:
        left_value = _binding_value(left["binding"], field)
        right_value = _binding_value(right["binding"], field)
        if left_value is not None and right_value is not None and left_value != right_value:
            gaps.append({
                "kind": "child_repository_bindings_differ", "field": field,
                "left": {"child_identity": deepcopy(left["identity"]),
                         "fact": deepcopy(left_value)},
                "right": {"child_identity": deepcopy(right["identity"]),
                          "fact": deepcopy(right_value)},
            })
    return gaps


def _pair_result(
    left: dict[str, Any], right: dict[str, Any], protected_prefixes: Sequence[str],
) -> dict[str, Any]:
    gaps = sorted(
        left["gaps"] + right["gaps"] + _pair_binding_gaps(left, right),
        key=canonical_json)
    matches = []
    if _sequence(left["paths"]) and _sequence(right["paths"]):
        valid_left = [path for path in left["paths"] if isinstance(path, str) and path]
        valid_right = [path for path in right["paths"] if isinstance(path, str) and path]
        matches.extend(_path_matches(
            left["identity"], valid_left, right["identity"], valid_right))
    matches.extend(_fact_matches(left, right))
    matches = sorted(matches, key=canonical_json)

    if gaps:
        classification = UNKNOWN
    elif matches:
        classification = PROVEN_CONFLICT
    else:
        classification = PROVEN_DISJOINT

    protected = [
        identity for identity, paths in (
            (left["identity"], left["paths"]), (right["identity"], right["paths"]))
        if _touches_protected(paths, protected_prefixes)
    ]
    blockers = []
    if classification != PROVEN_DISJOINT:
        blockers.append(classification)
    if protected:
        blockers.append("protected_writable_scope")
    bypass_candidate = not blockers

    return {
        "children": [deepcopy(left["identity"]), deepcopy(right["identity"])],
        "classification": classification,
        "evidence": {
            "repository_bindings": [
                {"child_identity": deepcopy(left["identity"]),
                 "binding": deepcopy(left["binding"])},
                {"child_identity": deepcopy(right["identity"]),
                 "binding": deepcopy(right["binding"])},
            ],
            "approved_writable_paths": [
                {"child_identity": deepcopy(left["identity"]),
                 "paths": deepcopy(left["paths"])},
                {"child_identity": deepcopy(right["identity"]),
                 "paths": deepcopy(right["paths"])},
            ],
            "facts_compared": {
                category: [
                    {"child_identity": deepcopy(left["identity"]),
                     "facts": deepcopy(left["facts"][category])},
                    {"child_identity": deepcopy(right["identity"]),
                     "facts": deepcopy(right["facts"][category])},
                ] for category in _FACT_SPECS
            },
            "matches": matches,
            "gaps": gaps,
            "protected_scope_children": deepcopy(protected),
        },
        "overlap_lease_bypass_candidate": bypass_candidate,
        "overlap_lease_bypass_blockers": blockers,
        "authority": {
            "authorizes_overlap_lease_bypass": False,
            "authorizes_launch": False,
            "authorizes_integration": False,
            "capacity_change": {"repository": 0, "engine": 0, "host": 0},
        },
        "combined_candidate_requirement": deepcopy(COMBINED_CANDIDATE_REQUIREMENT),
    }


def classify_program_conflicts(
    children: Sequence[Mapping[str, Any]], *,
    protected_prefixes: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Classify every unordered Program child pair exactly once.

    ``children`` may use ``identity`` (of any JSON-shaped type) or the usual
    ``child_id``/``id`` aliases.  Each child supplies approved writable paths,
    a current repository binding, and a dossier whose complete fact catalog
    contains every category in ``_FACT_SPECS``.  Empty lists are affirmative
    evidence of no facts; omitted categories are unknown, not empty.
    """
    if not _sequence(children):
        raise ValueError("program_conflicts.children_invalid")
    prepared = [_prepare_child(child) for child in children
                if isinstance(child, Mapping)]
    if len(prepared) != len(children):
        raise ValueError("program_conflicts.child_invalid")
    prepared.sort(key=lambda child: canonical_json(child["identity"]))
    identity_keys = [canonical_json(child["identity"]) for child in prepared]
    if len(set(identity_keys)) != len(identity_keys):
        raise ValueError("program_conflicts.duplicate_child_identity")
    prefixes = tuple(
        AdmissionController.PROTECTED_ADMISSION_PREFIXES
        if protected_prefixes is None else protected_prefixes)
    results = [_pair_result(left, right, prefixes)
               for left, right in combinations(prepared, 2)]
    return {
        "child_identities": [deepcopy(child["identity"]) for child in prepared],
        "child_count": len(prepared),
        "pair_count": len(results),
        "results": results,
        "authority": {
            "advisory_only": True,
            "authorizes_launch": False,
            "authorizes_integration": False,
            "capacity_change": {"repository": 0, "engine": 0, "host": 0},
        },
        "combined_candidate_requirement": deepcopy(COMBINED_CANDIDATE_REQUIREMENT),
    }


# A descriptive alias for callers that name the operation by its output set.
classify_program_child_pairs = classify_program_conflicts
