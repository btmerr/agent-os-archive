"""Pure read-time artifact diffing and downstream impact projections."""

from __future__ import annotations

from collections import Counter, defaultdict, deque
import json
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from .graph import Graph, GraphError, Node
from .ids import content_digest
from .repository_index import validate_repository_index

DEFAULT_NODE_CAP = 500
DEFAULT_DEPTH_CAP = 12
VALUE_LIMIT = 500

IMPACT_DOSSIER_FORMAT = "agentos-impact-dossier"
IMPACT_DOSSIER_VERSION = 1
IMPACT_EVIDENCE_SCHEMA_VERSION = 1
PROVENANCE_LAYER_NAME = "provenance impact"
DEFAULT_SOURCE_TRAVERSAL_CAP = 500

_DIGEST_KEYS = ("evidence_digest", "digest")
_BINDING_ALIASES = {
    "repository_identity": ("repository_identity", "repository", "repository_id"),
    "base_commit": ("base_commit", "base"),
    "tree_digest": ("tree_digest", "tree"),
    "manifest_digest": ("manifest_digest", "changed_manifest_digest"),
    "dependency_evidence_digest": ("dependency_evidence_digest", "dependency_digest"),
    "test_evidence_digest": ("test_evidence_digest", "test_digest"),
    "artifact_provenance_digest": ("artifact_provenance_digest", "provenance_digest"),
}

_AUTHORITY_FIELDS = {
    "Mission": frozenset({
        "goal", "outcome", "included_scope", "excluded_scope",
        "writable_paths", "verification_commands", "network", "limits",
    }),
}
LINEAGE_OUTGOING_EDGE_TYPES = frozenset({
    "executed_as", "produced", "reviewed_by", "delivered_as",
})
LINEAGE_INCOMING_EDGE_TYPES = frozenset({
    "decides", "answers", "proposes", "receipt_of", "derived_from",
    "supersedes",
})


def _small(value: Any) -> Any:
    """Return JSON-safe values, truncating large leaves and containers."""
    if isinstance(value, str):
        return value if len(value) <= VALUE_LIMIT else value[:VALUE_LIMIT] + "…"
    if isinstance(value, dict):
        items = list(value.items())
        out = {str(key): _small(item) for key, item in items[:50]}
        if len(items) > 50:
            out["…"] = f"{len(items) - 50} more fields"
        return out
    if isinstance(value, (list, tuple)):
        out = [_small(item) for item in value[:50]]
        if len(value) > 50:
            out.append(f"… {len(value) - 50} more items")
        return out
    try:
        json.dumps(value)
        return value
    except (TypeError, ValueError):
        return _small(str(value))


def artifact_diff(graph: Graph, node_id: str, against_id: str) -> dict[str, Any]:
    """Structurally diff two immutable artifact payloads without graph writes."""
    before = graph.require(node_id)
    after = graph.require(against_id)
    before_payload = dict(before.payload)
    after_payload = dict(after.payload)
    before_keys, after_keys = set(before_payload), set(after_payload)
    changed = [
        {"field": field, "before": _small(before_payload[field]),
         "after": _small(after_payload[field])}
        for field in sorted(before_keys & after_keys)
        if before_payload[field] != after_payload[field]
    ]
    added = [
        {"field": field, "after": _small(after_payload[field])}
        for field in sorted(after_keys - before_keys)
    ]
    removed = [
        {"field": field, "before": _small(before_payload[field])}
        for field in sorted(before_keys - after_keys)
    ]
    touched = {item["field"] for item in changed + added + removed}
    authority = _AUTHORITY_FIELDS.get(before.type, frozenset())
    return {
        "node_id": before.id,
        "against": after.id,
        "node_type": before.type,
        "against_type": after.type,
        "type_mismatch": before.type != after.type,
        "changed": changed,
        "added": added,
        "removed": removed,
        "consequential": bool(touched & authority),
    }


def _label(node: Node) -> str:
    for key in ("title", "goal", "statement", "effect", "choice", "url",
                "kind", "status", "engine", "text"):
        value = node.payload.get(key)
        if value not in (None, "", []):
            rendered = str(value).replace("\n", " ")
            return rendered[:117] + ("…" if len(rendered) > 117 else "")
    return node.type


def _steps(graph: Graph, node_id: str) -> list[tuple[object, Node]]:
    pairs = []
    for edge_type in sorted(LINEAGE_OUTGOING_EDGE_TYPES):
        pairs.extend(graph.neighbors(
            node_id, edge_type=edge_type, direction="out", kind="asserted"))
    for edge_type in sorted(LINEAGE_INCOMING_EDGE_TYPES):
        pairs.extend(graph.neighbors(
            node_id, edge_type=edge_type, direction="in", kind="asserted"))
    return sorted(pairs, key=lambda pair: (
        pair[0].type, pair[1].created_at, pair[1].id, pair[0].id))


def _raw(node: Node | None) -> dict[str, Any] | None:
    if node is None:
        return None
    return {"id": node.id, "type": node.type, "digest": node.digest,
            "created_at": node.created_at, "label": _label(node),
            "payload": _small(dict(node.payload))}


def artifact_impact(
    graph: Graph, node_id: str, *, node_cap: int = DEFAULT_NODE_CAP,
    depth_cap: int = DEFAULT_DEPTH_CAP,
) -> dict[str, Any]:
    """Return the bounded dependency-direction closure from one artifact."""
    root = graph.require(node_id)
    if node_cap < 0 or depth_cap < 0:
        raise ValueError("node_cap and depth_cap must be non-negative")
    seen = {root.id}
    queue = deque([(root.id, 0)])
    downstream: list[dict[str, Any]] = []
    truncated = False
    truncation_reasons: set[str] = set()

    while queue:
        current, depth = queue.popleft()
        steps = _steps(graph, current)
        if depth >= depth_cap:
            if any(node.id not in seen for _, node in steps):
                truncated = True
                truncation_reasons.add("depth_cap")
            continue
        for edge, node in steps:
            if node.id in seen:
                continue
            if len(downstream) >= node_cap:
                truncated = True
                truncation_reasons.add("node_cap")
                continue
            seen.add(node.id)
            next_depth = depth + 1
            downstream.append({
                "id": node.id, "type": node.type,
                "created_at": node.created_at, "depth": next_depth,
                "edge_type": edge.type, "label": _label(node),
            })
            queue.append((node.id, next_depth))

    counts = dict(sorted(Counter(item["type"] for item in downstream).items()))
    head_error = None
    try:
        head = graph.head_of(root.id)
    except GraphError as exc:
        if exc.code != "graph.supersedes_cycle":
            raise
        # The dependency closure itself remains useful on malformed historical
        # data. There is no authoritative head when the version relation cycles.
        head = root
        head_error = exc.code
    superseded_by = _raw(head) if head.id != root.id else None
    previous = graph.neighbors(
        root.id, edge_type="supersedes", direction="out", kind="asserted")
    previous.sort(key=lambda pair: (pair[1].created_at, pair[1].id))
    diff_from_previous = (
        artifact_diff(graph, previous[-1][1].id, root.id) if previous else None)

    nodes = {item["id"]: graph.require(item["id"]) for item in downstream}
    approvals = []
    for decision in sorted(
            (node for node in nodes.values() if node.type == "Decision"),
            key=lambda node: (node.created_at, node.id)):
        bound = decision.payload.get("mission_digest")
        if not bound:
            continue
        answers = [node for _, node in graph.neighbors(
            decision.id, edge_type="answers", direction="in", kind="asserted")
                   if node.type == "Answer"]
        answers.sort(key=lambda node: (node.created_at, node.id))
        approval = next((node for node in reversed(answers)
                         if node.payload.get("choice") == "approve"), None)
        approvals.append({
            "decision_id": decision.id,
            "mission_digest": bound,
            "current_head_id": head.id,
            "current_head_digest": head.digest,
            "approving_answer": _raw(approval),
            "invalidated": bound != head.digest,
        })

    delivery = []
    for pr in sorted((node for node in nodes.values() if node.type == "PullRequest"),
                     key=lambda node: (node.created_at, node.id)):
        receipts = [node for _, node in graph.neighbors(
            pr.id, edge_type="receipt_of", direction="in", kind="asserted")
                    if node.type == "Receipt"]
        receipts.sort(key=lambda node: (node.created_at, node.id))
        merge_receipts = [node for node in receipts
                          if node.payload.get("effect") == "merge"]
        delivery.append({
            "pull_request": _raw(pr),
            "receipts": [_raw(node) for node in receipts],
            "merge_receipts": [_raw(node) for node in merge_receipts],
            "merged": bool(merge_receipts),
        })

    qualifiers = []
    if approvals:
        qualifiers.append(f"{sum(bool(a['invalidated']) for a in approvals)} stale approval(s)")
    if delivery:
        qualifiers.append(f"{sum(bool(item['merged']) for item in delivery)} merged delivery(s)")
    suffix = "; " + ", ".join(qualifiers) if qualifiers else ""
    if truncated:
        suffix += "; result truncated"
    return {
        "node_id": root.id,
        "node_type": root.type,
        "current_head_id": head.id,
        "current_head_digest": head.digest,
        "head_error": head_error,
        "downstream": downstream,
        "counts": counts,
        "superseded_by": superseded_by,
        "diff_from_previous": diff_from_previous,
        "approvals": approvals,
        "delivery": delivery,
        "truncated": truncated,
        "truncation": {
            "reasons": sorted(truncation_reasons),
            "node_cap": node_cap, "depth_cap": depth_cap,
        },
        "summary": f"{len(downstream)} downstream artifact(s) across {len(counts)} type(s){suffix}.",
    }


# -- base-bound source/test/provenance dossier ---------------------------


def _without_digest(value: Mapping[str, Any]) -> dict[str, Any]:
    return {key: item for key, item in value.items() if key not in _DIGEST_KEYS}


def evidence_digest(value: Mapping[str, Any] | Sequence[Any]) -> str:
    """Return the canonical digest used to bind prerequisite evidence.

    Evidence producers may carry either ``evidence_digest`` or the older
    generic ``digest`` projection.  Neither stored projection hashes itself.
    """
    body = _without_digest(value) if isinstance(value, Mapping) else list(value)
    return content_digest(body)


def _stored_digest(value: Mapping[str, Any] | Sequence[Any]) -> str:
    if isinstance(value, Mapping):
        for key in _DIGEST_KEYS:
            stored = value.get(key)
            if isinstance(stored, str):
                return stored
    return evidence_digest(value)


def _fact_list(evidence: Mapping[str, Any] | Sequence[Any], *keys: str) -> list[dict[str, Any]]:
    if isinstance(evidence, Mapping):
        raw: Any = None
        for key in keys:
            if key in evidence:
                raw = evidence[key]
                break
        if raw is None:
            raw = []
    else:
        raw = evidence
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
        return []
    return [dict(item) for item in raw if isinstance(item, Mapping)]


def _binding(value: Mapping[str, Any]) -> Mapping[str, Any]:
    nested = value.get("binding")
    return nested if isinstance(nested, Mapping) else value


def _binding_value(value: Mapping[str, Any], name: str) -> Any:
    binding = _binding(value)
    for alias in _BINDING_ALIASES[name]:
        result = binding.get(alias)
        if isinstance(result, Mapping) and name == "repository_identity":
            result = result.get("identity")
        if result is not None:
            return result
    repository = binding.get("repository")
    if isinstance(repository, Mapping):
        nested_names = {
            "repository_identity": ("identity", "id", "slug"),
            "base_commit": ("base_commit", "base"),
            "tree_digest": ("tree_digest", "tree"),
        }.get(name, ())
        for nested_name in nested_names:
            if repository.get(nested_name) is not None:
                return repository[nested_name]
    return None


def _binding_mismatches(
    label: str, value: Mapping[str, Any], expected: Mapping[str, Any],
    fields: Iterable[str],
) -> list[dict[str, Any]]:
    mismatches = []
    for field in fields:
        actual = _binding_value(value, field)
        wanted = expected[field]
        if actual != wanted:
            mismatches.append({
                "input": label, "field": field,
                "expected": wanted, "actual": actual,
                "reason": "missing" if actual is None else "mismatch",
            })
    return mismatches


def _changed_paths(manifest: Mapping[str, Any]) -> tuple[list[str], set[str]]:
    entries = manifest.get("entries")
    if not isinstance(entries, Sequence) or isinstance(entries, (str, bytes)):
        return [], set()
    paths: set[str] = set()
    generated: set[str] = set()
    for entry in entries:
        if not isinstance(entry, Mapping):
            continue
        current = entry.get("new_path") or entry.get("path") or entry.get("old_path")
        if not isinstance(current, str) or not current:
            continue
        paths.add(current)
        if entry.get("generated") is True:
            generated.add(current)
    return sorted(paths), generated


def _dependency_relation(fact: Mapping[str, Any]) -> tuple[str, str] | None:
    consumer = fact.get("consumer") or fact.get("from")
    dependency = fact.get("dependency") or fact.get("to")
    if not isinstance(consumer, str) or not isinstance(dependency, str):
        return None
    if not consumer or not dependency:
        return None
    return consumer, dependency


def _confidence(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 1.0
    return min(1.0, max(0.0, float(value)))


def _source_layer(
    manifest: Mapping[str, Any], dependency_evidence: Mapping[str, Any] | Sequence[Any],
    *, traversal_cap: int,
) -> dict[str, Any]:
    if traversal_cap < 0:
        raise ValueError("traversal_cap must be non-negative")
    changed, generated_changed = _changed_paths(manifest)
    relations = _fact_list(dependency_evidence, "facts", "dependencies", "relations")
    outgoing: dict[str, list[tuple[str, dict[str, Any]]]] = defaultdict(list)
    known_source: set[str] = set()
    for fact in relations:
        relation = _dependency_relation(fact)
        if relation is None or fact.get("resolved") is False or fact.get("supported") is False:
            continue
        consumer, dependency = relation
        known_source.update((consumer, dependency))
        outgoing[dependency].append((consumer, fact))
    for values in outgoing.values():
        values.sort(key=lambda pair: (pair[0], content_digest(pair[1])))

    declared_files = []
    if isinstance(dependency_evidence, Mapping):
        declared_files = dependency_evidence.get("source_files") or dependency_evidence.get("files") or []
    if isinstance(declared_files, Sequence) and not isinstance(declared_files, (str, bytes)):
        known_source.update(item for item in declared_files if isinstance(item, str))
    changed_source = [path for path in changed if path in known_source]
    if not known_source:
        changed_source = [path for path in changed if not path.startswith("tests/")]

    consumers: dict[str, dict[str, Any]] = {}
    cycles: dict[tuple[str, ...], dict[str, Any]] = {}
    queue = deque((path, 0, (path,), [], 1.0) for path in changed_source)
    omitted: set[str] = set()
    while queue:
        dependency, depth, ancestry, path_evidence, path_confidence = queue.popleft()
        for consumer, relation in outgoing.get(dependency, []):
            relationship = {
                "dependency": dependency,
                "consumer": consumer,
                "kind": relation.get("kind") or relation.get("relationship") or "dependency",
                "confidence": _confidence(relation.get("confidence")),
                "evidence": relation.get("evidence") or relation.get("location"),
            }
            next_evidence = path_evidence + [relationship]
            next_confidence = min(path_confidence, relationship["confidence"])
            if consumer in ancestry:
                start = ancestry.index(consumer)
                members = ancestry[start:] + (consumer,)
                canonical = tuple(sorted(set(members)))
                cycles[canonical] = {
                    "members": list(canonical),
                    "relationship_evidence": next_evidence,
                    "confidence": next_confidence,
                }
                continue
            candidate = {
                "path": consumer,
                "relationship": "direct" if depth == 0 else "transitive",
                "depth": depth + 1,
                "changed_dependency": ancestry[0],
                "relationship_evidence": next_evidence,
                "confidence": next_confidence,
            }
            prior = consumers.get(consumer)
            if prior is None:
                if len(consumers) >= traversal_cap:
                    omitted.add(consumer)
                    continue
                consumers[consumer] = candidate
                queue.append((consumer, depth + 1, ancestry + (consumer,),
                              next_evidence, next_confidence))
            elif (candidate["depth"], candidate["changed_dependency"],
                  content_digest(candidate["relationship_evidence"])) < (
                      prior["depth"], prior["changed_dependency"],
                      content_digest(prior["relationship_evidence"])):
                consumers[consumer] = candidate

    dynamic = _fact_list(dependency_evidence, "dynamic_references", "unresolved_dynamic_references")
    unsupported = _fact_list(dependency_evidence, "unsupported_regions", "unsupported")
    unsupported.extend({
        "kind": "unresolved_dynamic_reference", **fact,
    } for fact in dynamic)
    if omitted:
        unsupported.append({
            "kind": "traversal_cap", "reason": "source consumer traversal cap reached",
            "omitted_paths": sorted(omitted), "omitted_count": len(omitted),
        })

    generated_effects = []
    for path in sorted(generated_changed):
        available = [
            item for item in consumers.values()
            if item["changed_dependency"] == path
        ]
        generated_effects.append({
            "path": path, "generated": True,
            "available_dependency_evidence": available,
            "generated_internals_confirmed": False,
        })
        unsupported.append({
            "kind": "generated_internals", "path": path,
            "reason": "generated internals were not supplied as confirmed dependency facts",
        })

    confirmed = sorted(consumers.values(), key=lambda item: (item["depth"], item["path"]))
    affected = sorted(set(changed_source) | set(consumers))
    facts = {
        "changed_source_paths": changed_source,
        "direct_consumers": [item for item in confirmed if item["depth"] == 1],
        "transitive_consumers": [item for item in confirmed if item["depth"] > 1],
        "consumers": confirmed,
        "cycles": [cycles[key] for key in sorted(cycles)],
        "generated_file_effects": generated_effects,
        "affected_source_paths": affected,
        "consumer_count": len(confirmed),
        "code_blast_radius": len(affected),
    }
    layer = {
        "name": "source consumers", "facts": facts,
        "confidence": min((item["confidence"] for item in confirmed), default=1.0),
        "unsupported_regions": sorted(unsupported, key=content_digest),
        "truncated": bool(omitted),
        "truncation": {"cap": traversal_cap, "omitted_count": len(omitted),
                       "omitted_paths": sorted(omitted)},
    }
    layer["evidence_digest"] = evidence_digest(layer)
    return layer


def _test_relation(fact: Mapping[str, Any]) -> tuple[str, str] | None:
    test = fact.get("test") or fact.get("test_path") or fact.get("consumer")
    source = fact.get("source") or fact.get("source_path") or fact.get("dependency")
    if isinstance(test, str) and test and isinstance(source, str) and source:
        return test, source
    return None


def _test_layer(source_layer: Mapping[str, Any], test_evidence: Mapping[str, Any] | Sequence[Any]) -> dict[str, Any]:
    relations = _fact_list(test_evidence, "facts", "coverage", "relations")
    by_source: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for fact in relations:
        relation = _test_relation(fact)
        if relation is None or fact.get("supported") is False:
            continue
        test, source = relation
        by_source[source].append({
            "test": test, "source": source,
            "kind": fact.get("kind") or "test_dependency",
            "confidence": _confidence(fact.get("confidence")),
            "evidence": fact.get("evidence") or fact.get("location"),
        })
    affected = source_layer["facts"]["affected_source_paths"]
    covered = []
    tests: set[str] = set()
    uncovered = []
    for source in affected:
        support = sorted(by_source.get(source, []), key=lambda item: (item["test"], content_digest(item)))
        if support:
            tests.update(item["test"] for item in support)
            covered.append({"source": source, "support": support})
        else:
            uncovered.append({"source": source, "reason": "no supported test evidence"})
    unsupported = _fact_list(test_evidence, "unsupported_regions", "unsupported")
    facts = {"affected_tests": sorted(tests), "covered_source_facts": covered,
             "uncovered_source_facts": uncovered}
    confidence_values = [item["confidence"] for group in covered for item in group["support"]]
    layer = {
        "name": "test coverage", "facts": facts,
        "confidence": min(confidence_values, default=0.0 if affected else 1.0),
        "unsupported_regions": sorted(unsupported, key=content_digest),
        "truncated": False,
        "truncation": {"cap": None, "omitted_count": 0, "omitted_paths": []},
    }
    layer["evidence_digest"] = evidence_digest(layer)
    return layer


def _provenance_layer(artifact_provenance: Mapping[str, Any] | Sequence[Any]) -> dict[str, Any]:
    links = _fact_list(artifact_provenance, "facts", "links", "lineage")
    unsupported = _fact_list(artifact_provenance, "unsupported_regions", "unsupported")
    facts = {"artifact_links": sorted(links, key=content_digest),
             "affected_source_paths": [], "consumer_count": 0,
             "code_blast_radius": 0}
    layer = {
        "name": PROVENANCE_LAYER_NAME, "facts": facts,
        "confidence": min((_confidence(item.get("confidence")) for item in links), default=1.0),
        "unsupported_regions": sorted(unsupported, key=content_digest),
        "truncated": False,
        "truncation": {"cap": None, "omitted_count": 0, "omitted_paths": []},
    }
    layer["evidence_digest"] = evidence_digest(layer)
    return layer


def _metric(expected: set[str], reported: set[str], universe: set[str]) -> dict[str, Any]:
    true_positives = len(reported & expected)
    false_positives = len(reported - expected)
    false_negatives = len(expected - reported)
    negative_denominator = len(universe - expected)
    positive_denominator = len(expected)
    return {
        "true_positives": true_positives,
        "false_positives": false_positives,
        "false_positive_denominator": negative_denominator,
        "false_positive_rate": (false_positives / negative_denominator
                                if negative_denominator else None),
        "false_negatives": false_negatives,
        "false_negative_denominator": positive_denominator,
        "false_negative_rate": (false_negatives / positive_denominator
                                if positive_denominator else None),
    }


def evaluate_impact_cases(cases: Sequence[Mapping[str, Any]] | None) -> dict[str, Any]:
    """Measure deterministic source-consumer and test-coverage findings."""
    source_expected: set[str] = set()
    source_reported: set[str] = set()
    source_universe: set[str] = set()
    test_expected: set[str] = set()
    test_reported: set[str] = set()
    test_universe: set[str] = set()
    for case in cases or ():
        for prefix, expected, reported, universe in (
            ("source", source_expected, source_reported, source_universe),
            ("test", test_expected, test_reported, test_universe),
        ):
            label = str(case.get("id") or len(universe)) + ":"
            expected_items = case.get(f"{prefix}_expected") or ()
            reported_items = case.get(f"{prefix}_reported") or ()
            universe_items = case.get(f"{prefix}_universe") or tuple(expected_items) + tuple(reported_items)
            expected.update(label + str(item) for item in expected_items)
            reported.update(label + str(item) for item in reported_items)
            universe.update(label + str(item) for item in universe_items)
    return {
        "case_count": len(cases or ()),
        "source_consumer": _metric(source_expected, source_reported, source_universe),
        "test_coverage": _metric(test_expected, test_reported, test_universe),
    }


def impact_evidence_from_index(
    index: Mapping[str, Any], *, manifest_digest: str,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Project one validated repository index into dossier evidence layers."""
    validate_repository_index(index)
    bound = index["binding"]
    binding = {
        "repository_identity": bound["repository_identity"],
        "base_commit": bound["base_commit"],
        "tree_digest": bound["tree_digest"],
        "manifest_digest": manifest_digest,
    }
    unknown = list(index.get("unsupported_regions") or ())
    unknown.extend({"kind": "ambiguous_static_fact", **item}
                   for item in index.get("ambiguous_facts") or ())
    unknown.extend({"kind": f"{item.get('kind', 'excluded')}_boundary", **item}
                   for item in index.get("boundaries") or ())
    dependency: dict[str, Any] = {
        "binding": binding, "repository_index_digest": index["digest"],
        "facts": [item for item in index.get("dependencies") or ()
                  if not str(item.get("consumer") or "").startswith("tests/")],
        "source_files": [item["path"] for item in index.get("modules") or ()],
        "symbols": list(index.get("symbols") or ()),
        "public_interfaces": list(index.get("public_interfaces") or ()),
        "call_candidates": list(index.get("call_candidates") or ()),
        "reference_candidates": list(index.get("reference_candidates") or ()),
        "dependency_cycles": list(index.get("dependency_cycles") or ()),
        "registries": index.get("registries") or {},
        "unsupported_regions": unknown,
    }
    dependency["evidence_digest"] = evidence_digest(dependency)
    tests: dict[str, Any] = {
        "binding": binding, "repository_index_digest": index["digest"],
        "facts": list(index.get("test_consumers") or ()),
        "registries": {"tests": (index.get("registries") or {}).get("tests")},
        "unsupported_regions": unknown,
    }
    tests["evidence_digest"] = evidence_digest(tests)
    return dependency, tests


def record_impact_dossier(
    graph: Graph, *, proposed_candidate: Mapping[str, Any],
    observed_candidate: Mapping[str, Any], changed_manifest: Mapping[str, Any],
    repository_identity: str, base_commit: str, tree_digest: str,
    dependency_evidence: Mapping[str, Any] | Sequence[Any] | None = None,
    test_evidence: Mapping[str, Any] | Sequence[Any] | None = None,
    artifact_provenance: Mapping[str, Any] | Sequence[Any] = (),
    manifest_digest: str | None = None, traversal_cap: int = DEFAULT_SOURCE_TRAVERSAL_CAP,
    evaluation_cases: Sequence[Mapping[str, Any]] | None = None,
    creator: str = "agentos.impact", hard_policy_result: Any = None,
    repository_index: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Validate one base-bound candidate and append exactly one Evidence dossier.

    Every validation completes before ``Graph.put_node`` is reached.  A stale
    or inconsistent input therefore returns an explicit refusal while leaving
    the append-only graph untouched; this function never refreshes an input.
    """
    manifest_actual = evidence_digest(changed_manifest)
    manifest_wanted = manifest_digest or _stored_digest(changed_manifest)
    if repository_index is not None:
        dependency_evidence, test_evidence = impact_evidence_from_index(
            repository_index, manifest_digest=manifest_wanted)
    if dependency_evidence is None or test_evidence is None:
        raise ValueError(
            "dependency_evidence and test_evidence, or repository_index, are required")
    dependency_actual = evidence_digest(dependency_evidence)
    test_actual = evidence_digest(test_evidence)
    provenance_actual = evidence_digest(artifact_provenance)
    expected = {
        "repository_identity": repository_identity,
        "base_commit": base_commit,
        "tree_digest": tree_digest,
        "manifest_digest": manifest_wanted,
        "dependency_evidence_digest": dependency_actual,
        "test_evidence_digest": test_actual,
        "artifact_provenance_digest": provenance_actual,
    }
    mismatches: list[dict[str, Any]] = []
    if manifest_actual != manifest_wanted:
        mismatches.append({"input": "changed_manifest", "field": "manifest_digest",
                           "expected": manifest_wanted, "actual": manifest_actual,
                           "reason": "digest_mismatch"})
    for label, value in (
        ("dependency_evidence", dependency_evidence),
        ("test_evidence", test_evidence),
        ("artifact_provenance", artifact_provenance),
    ):
        if isinstance(value, Mapping):
            stored = next((value.get(key) for key in _DIGEST_KEYS if value.get(key) is not None), None)
            actual = {"dependency_evidence": dependency_actual,
                      "test_evidence": test_actual,
                      "artifact_provenance": provenance_actual}[label]
            if stored is not None and stored != actual:
                mismatches.append({"input": label, "field": "evidence_digest",
                                   "expected": stored, "actual": actual,
                                   "reason": "digest_mismatch"})
    candidate_fields = tuple(expected)
    mismatches.extend(_binding_mismatches("proposed_candidate", proposed_candidate,
                                         expected, candidate_fields))
    mismatches.extend(_binding_mismatches("observed_candidate", observed_candidate,
                                         expected, candidate_fields))
    prerequisite_fields = ("repository_identity", "base_commit", "tree_digest", "manifest_digest")
    for label, value in (
        ("dependency_evidence", dependency_evidence),
        ("test_evidence", test_evidence),
        ("artifact_provenance", artifact_provenance),
    ):
        if not isinstance(value, Mapping):
            mismatches.append({"input": label, "field": "binding", "expected": "mapping",
                               "actual": type(value).__name__, "reason": "missing"})
        else:
            mismatches.extend(_binding_mismatches(label, value, expected, prerequisite_fields))
    if mismatches:
        fields = sorted({item["field"] for item in mismatches})
        stale = "base_commit" in fields
        return {
            "status": "refused", "recorded": False,
            "code": "impact.stale_base" if stale else "impact.binding_mismatch",
            "message": "impact dossier refused; stale or inconsistent input was not refreshed",
            "mismatches": mismatches,
            "binding": expected,
        }

    source = _source_layer(changed_manifest, dependency_evidence, traversal_cap=traversal_cap)
    tests = _test_layer(source, test_evidence)
    provenance = _provenance_layer(artifact_provenance)
    binding = dict(expected)
    binding["binding_digest"] = content_digest(expected)
    payload: dict[str, Any] = {
        "format": IMPACT_DOSSIER_FORMAT,
        "format_version": IMPACT_DOSSIER_VERSION,
        "binding": binding,
        "candidate": {"proposed": dict(proposed_candidate),
                      "observed": dict(observed_candidate)},
        "layers": {"source_consumers": source, "test_coverage": tests,
                   "provenance_impact": provenance},
        "evaluation": evaluate_impact_cases(evaluation_cases),
        "advisory": {
            "advisory_only": True, "raises_risk_or_uncertainty_only": True,
            "creates_approval": False, "grants_authority": False,
            "overrides_hard_policy": False,
            "hard_policy_result": hard_policy_result,
        },
    }
    payload["dossier_digest"] = content_digest(payload)
    node = graph.put_node(
        "Evidence", payload, {"creator": creator},
        schema_version=IMPACT_EVIDENCE_SCHEMA_VERSION,
    )
    return {"status": "recorded", "recorded": True,
            "evidence_id": node.id, "evidence_digest": node.digest,
            "dossier": payload}


# Descriptive alias retained for callers that construct before recording.
create_impact_dossier = record_impact_dossier
