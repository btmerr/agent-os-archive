"""Non-binding review lenses — deterministic, fixture-only, advisory.

A lens is a narrow second look at a candidate diff, offered alongside (never
instead of) the existing independent binding review. This module is pure:
no graph reads/writes, no provider transport, no network access, no diff
capture. Every function here consumes plain data a caller already holds and
returns plain data; nothing here invokes a live review flow or changes
binding review policy.

Six lenses are fixed and exhaustive -- no persona registry, no configurable
list. Exactly one may be selected for a high-risk mission (never zero, never
more than one); a low-risk mission selects none, so it keeps exactly the
existing independent binding review. A lens receives only the approved
Mission's declared fields plus observed candidate/verification evidence --
never an executor prompt, message, reasoning trace, self-assessment, or
persuasion. Findings carry a file/chunk anchor, evidence, explicit
uncertainty, and a legal-blocker/advisory classification; equivalent
findings collapse, conflicting ones do not.

The final fixture selector preserves the binding GateVerdict byte-for-byte:
a lens can inform an owner, never approve, block, vote, or stand in for
reviewer-provider independence. Independence is decided solely by comparing
the binding reviewer's vendor against the executor's vendor.

The last section adds the cumulative finding frontier the binding review
carries across repair rounds. A finding keeps one lineage identity while the
candidate head moves, every round disposes of every prior finding, and the
blocker selector returns only current, legal, binding findings. The frontier
is data: it records what a review found and what happened to it, and never
approves, blocks, votes, or changes who reviews.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
import fnmatch
import re
from typing import Mapping, Sequence

from .calibration import SEVERITIES
from .ids import content_digest
from .architecture_contract import require_projection_binding


class ReviewLensError(ValueError):
    """A lens input or output does not match its documented shape."""


class LensContaminationError(ReviewLensError):
    """A lens request would have carried executor material into a lens."""


class ProviderIndependenceError(ReviewLensError):
    """The binding reviewer is not independent of the executor's provider."""


# ---------------------------------------------------------------------------
# The fixed candidate lenses
# ---------------------------------------------------------------------------

CLASSIFICATIONS = frozenset({"legal_blocker", "advisory"})
UNCERTAINTY_LEVELS = frozenset({"low", "medium", "high"})
RISK_TIERS = frozenset({"low", "high"})


@dataclass(frozen=True)
class Lens:
    """One fixed, non-binding review angle."""

    id: str
    label: str
    focus: str
    risk_surfaces: frozenset[str]


LENSES: tuple[Lens, ...] = (
    Lens(
        id="intent_scope_fidelity", label="Intent / Scope Fidelity",
        focus="Does the candidate do what the approved Mission's goal and "
              "included scope say, and nothing outside its writable paths?",
        risk_surfaces=frozenset({"scope"}),
    ),
    Lens(
        id="behavioral_outcome", label="Behavioral Outcome",
        focus="Does the observed behavior satisfy the mission's declared "
              "success criteria under normal and edge inputs?",
        risk_surfaces=frozenset({"behavior"}),
    ),
    Lens(
        id="architecture_maintainability", label="Architecture / Maintainability",
        focus="Does the change preserve module boundaries and avoid "
              "structural churn beyond what the mission required?",
        risk_surfaces=frozenset({"architecture"}),
    ),
    Lens(
        id="security_authority_data_flow", label="Security / Authority / Data Flow",
        focus="Does the change preserve authority boundaries, and keep "
              "sensitive data flowing only where the mission authorized?",
        risk_surfaces=frozenset({"security"}),
    ),
    Lens(
        id="migration_reversibility", label="Migration / Reversibility",
        focus="Is a schema or data migration reversible, and safe under "
              "partial failure or replay?",
        risk_surfaces=frozenset({"migration"}),
    ),
    Lens(
        id="ui_device_accessibility", label="UI / Device / Accessibility Behavior",
        focus="Does the change preserve correct UI, device, and "
              "accessibility behavior for the surfaces it touches?",
        risk_surfaces=frozenset({"ui"}),
    ),
)

LENSES_BY_ID: dict[str, Lens] = {lens.id: lens for lens in LENSES}
_LENS_ID_BY_SURFACE: dict[str, str] = {
    next(iter(lens.risk_surfaces)): lens.id for lens in LENSES
}

# Highest-signal surface wins the single high-risk slot. "behavior" is the
# universal fallback: every non-empty changed-path list carries it, so a
# high-risk mission always resolves to exactly one lens.
_SELECTION_PRIORITY: tuple[str, ...] = (
    "security", "migration", "ui", "architecture", "scope", "behavior",
)

_SURFACE_MARKERS: dict[str, tuple[str, ...]] = {
    "security": (
        "auth", "secret", "credential", "token", "permission", "acl",
        "crypto", "password", "principals.py", "overseer.py",
    ),
    "migration": ("migrat", "schema", "alembic", "/db/", "ddl", "backfill"),
    "ui": (
        "ios/", "/web/", ".tsx", ".jsx", ".swift", "/ui/", "accessibility",
        "device",
    ),
    "architecture": (
        "__init__.py", "manifest.py", "invariants.py", "graph.py",
        "routing_ledger.py",
    ),
    "scope": ("mission.py", "policy.py", "routing.py"),
}

_DEPLOYMENT_MARKERS = (
    "deploy", "release", "docker", "kubernetes", "terraform", "helm",
    ".github/workflows/", "/ci/", "infrastructure", "runtime",
)
_DOSSIER_FORMAT = "agentos-impact-dossier"
_GROUP_SURFACES = {
    "affected_consumers": "architecture",
    "protected_boundaries": "security",
    "migrations_and_deployment": "migration",
    "platform_surfaces": "ui",
    "unknown_regions": "scope",
    "required_proof": "behavior",
}


class LensSelection(tuple):
    """Tuple-compatible selection plus the explanation for all fixed lenses."""

    def __new__(
        cls, selected: Sequence[Lens], *, decisions: Sequence[Mapping[str, object]],
        source: str, architecture_projection: Mapping[str, object] | None = None,
    ) -> "LensSelection":
        result = super().__new__(cls, tuple(selected))
        result.decisions = tuple(dict(item) for item in decisions)
        result.source = source
        result.architecture_projection = (
            dict(architecture_projection) if architecture_projection else None)
        return result

    def as_dict(self) -> dict:
        return {
            "source": self.source,
            "selected_lens_ids": [lens.id for lens in self],
            "lenses": [dict(item) for item in self.decisions],
            "architecture_projection": self.architecture_projection,
        }


def _sequence(value: object) -> list:
    return (list(value) if isinstance(value, Sequence)
            and not isinstance(value, (str, bytes)) else [])


def _dossier_payload(value: Mapping[str, object]) -> tuple[dict, str | None, str | None]:
    """Accept the recorded-result envelope or its canonical dossier payload."""
    if not isinstance(value, Mapping):
        raise ReviewLensError("impact_dossier must be a mapping")
    nested = value.get("dossier")
    raw = nested if isinstance(nested, Mapping) else value
    dossier = dict(raw)
    if (dossier.get("format") != _DOSSIER_FORMAT
            or dossier.get("format_version") != 1):
        raise ReviewLensError("impact_dossier has an unsupported format or version")
    identity = value.get("evidence_id") or value.get("id") \
        or dossier.get("evidence_id")
    digest = dossier.get("dossier_digest")
    return dossier, (str(identity) if identity else None), \
        (str(digest) if digest else None)


def _evidence_link(path: str, exact_ref: object = None) -> dict:
    link = {"dossier_path": path}
    if exact_ref is not None:
        link["exact_ref"] = exact_ref
    return link


def _paths_with_links(facts: Mapping[str, object]) -> list[tuple[str, dict]]:
    found: list[tuple[str, dict]] = []
    for key in ("changed_source_paths", "affected_source_paths"):
        for index, raw in enumerate(_sequence(facts.get(key))):
            if isinstance(raw, str) and raw:
                found.append((raw, _evidence_link(
                    f"$.layers.source_consumers.facts.{key}[{index}]", raw)))
    for index, raw in enumerate(_sequence(facts.get("consumers"))):
        if not isinstance(raw, Mapping):
            continue
        path = raw.get("path")
        if isinstance(path, str) and path:
            found.append((path, _evidence_link(
                f"$.layers.source_consumers.facts.consumers[{index}].path", path)))
    unique = {}
    for path, link in found:
        unique.setdefault((path, str(link)), (path, link))
    return [unique[key] for key in sorted(unique)]


def _relationship_links(consumers: Sequence[object]) -> list[dict]:
    links = []
    for consumer_index, consumer in enumerate(consumers):
        if not isinstance(consumer, Mapping):
            continue
        for relation_index, relation in enumerate(
                _sequence(consumer.get("relationship_evidence"))):
            if not isinstance(relation, Mapping):
                continue
            exact = relation.get("evidence") or relation.get("location")
            links.append(_evidence_link(
                "$.layers.source_consumers.facts.consumers"
                f"[{consumer_index}].relationship_evidence[{relation_index}]",
                exact))
    return links


def _group(items: Sequence[object], links: Sequence[Mapping[str, object]]) -> dict:
    return {"items": list(items), "evidence_links": [dict(link) for link in links]}


def project_impact_dossier(
    impact_dossier: Mapping[str, object], *,
    repository: Mapping[str, object] | None = None,
) -> dict:
    """Project the one canonical impact dossier into owner/lens evidence.

    The projection preserves exact producer references. It does not infer that
    unsupported, unknown, or truncated regions are safe.
    """
    dossier, identity, stored_digest = _dossier_payload(impact_dossier)
    computed_digest = content_digest({
        key: value for key, value in dossier.items() if key != "dossier_digest"
    })
    layers = dossier.get("layers")
    if not isinstance(layers, Mapping):
        raise ReviewLensError("impact_dossier.layers must be a mapping")
    source = layers.get("source_consumers")
    tests = layers.get("test_coverage")
    if not isinstance(source, Mapping) or not isinstance(tests, Mapping):
        raise ReviewLensError("impact_dossier is missing supported source or test layers")
    source_facts = source.get("facts")
    test_facts = tests.get("facts")
    if not isinstance(source_facts, Mapping) or not isinstance(test_facts, Mapping):
        raise ReviewLensError("impact_dossier layer facts must be mappings")

    paths = _paths_with_links(source_facts)
    consumers = _sequence(source_facts.get("consumers"))
    consumer_links = _relationship_links(consumers)
    boundary_items, boundary_links = [], []
    migration_items, migration_links = [], []
    platform_items, platform_links = [], []
    for path, link in paths:
        surfaces = infer_changed_surfaces([path])
        if "security" in surfaces:
            boundary_items.append(path)
            boundary_links.append(link)
        low = path.lower()
        if "migration" in surfaces or any(marker in low for marker in _DEPLOYMENT_MARKERS):
            migration_items.append(path)
            migration_links.append(link)
        if "ui" in surfaces:
            platform_items.append(path)
            platform_links.append(link)

    unknown_items, unknown_links = [], []
    support_limits = []
    for layer_name in sorted(layers):
        layer = layers[layer_name]
        if not isinstance(layer, Mapping):
            continue
        unsupported = _sequence(layer.get("unsupported_regions"))
        for index, item in enumerate(unsupported):
            unknown_items.append(item)
            unknown_links.append(_evidence_link(
                f"$.layers.{layer_name}.unsupported_regions[{index}]", item))
        truncation = layer.get("truncation")
        support_limits.append({
            "layer": layer_name,
            "confidence": layer.get("confidence"),
            "truncated": layer.get("truncated") is True,
            "truncation": dict(truncation) if isinstance(truncation, Mapping) else {},
            "unsupported_count": len(unsupported),
        })
        if layer.get("truncated") is True:
            item = {"kind": "truncated", "layer": layer_name,
                    "truncation": truncation or {}}
            unknown_items.append(item)
            unknown_links.append(_evidence_link(
                f"$.layers.{layer_name}.truncation", truncation or {}))

    proof_items, proof_links = [], []
    for key in ("affected_tests", "covered_source_facts", "uncovered_source_facts"):
        for index, item in enumerate(_sequence(test_facts.get(key))):
            proof_items.append(item)
            proof_links.append(_evidence_link(
                f"$.layers.test_coverage.facts.{key}[{index}]", item))
            if isinstance(item, Mapping):
                for support_index, support in enumerate(_sequence(item.get("support"))):
                    if isinstance(support, Mapping):
                        exact = support.get("evidence") or support.get("location")
                        proof_links.append(_evidence_link(
                            f"$.layers.test_coverage.facts.{key}[{index}]"
                            f".support[{support_index}]", exact))

    binding = dossier.get("binding")
    binding = binding if isinstance(binding, Mapping) else {}
    freshness_problems = []
    if stored_digest != computed_digest:
        freshness_problems.append("dossier_digest")
    binding_digest = binding.get("binding_digest")
    if (binding_digest is not None and binding_digest != content_digest({
            key: value for key, value in binding.items()
            if key != "binding_digest"})):
        freshness_problems.append("binding_digest")
    expected_base = (repository or {}).get("base_commit")
    if expected_base and binding.get("base_commit") != expected_base:
        freshness_problems.append("base_commit")
    expected_identity = ((repository or {}).get("slug")
                         or (repository or {}).get("root"))
    if expected_identity and binding.get("repository_identity") != expected_identity:
        freshness_problems.append("repository_identity")
    for key in ("tree_digest", "source_digest", "manifest_digest"):
        expected = (repository or {}).get(key)
        actual = (binding.get("source_digest") or binding.get("tree_digest")
                  or binding.get("dependency_evidence_digest")) \
            if key == "source_digest" else binding.get(key)
        if expected is not None and actual != expected:
            freshness_problems.append(key)

    groups = {
        "affected_consumers": _group(consumers, consumer_links),
        "protected_boundaries": _group(boundary_items, boundary_links),
        "migrations_and_deployment": _group(migration_items, migration_links),
        "platform_surfaces": _group(platform_items, platform_links),
        "unknown_regions": _group(unknown_items, unknown_links),
        "required_proof": _group(proof_items, proof_links),
    }
    return {
        "dossier_identity": identity or stored_digest,
        "dossier_digest": stored_digest,
        "freshness": {
            "status": "stale" if freshness_problems else "current",
            "problems": sorted(set(freshness_problems)),
            "base_commit": binding.get("base_commit"),
        },
        "support_limits": support_limits,
        "impact_evidence_may_be_incomplete": True,
        "groups": groups,
    }


def infer_changed_surfaces(changed_paths: Sequence[str]) -> frozenset[str]:
    """Deterministic surface tags implied by a set of changed file paths."""
    if isinstance(changed_paths, (str, bytes)) or not isinstance(changed_paths, Sequence):
        raise ReviewLensError("changed_paths must be a sequence of path strings")
    if not changed_paths:
        raise ReviewLensError("changed_paths must not be empty")
    tags: set[str] = {"behavior"}
    for raw in changed_paths:
        if not isinstance(raw, str) or not raw.strip():
            raise ReviewLensError(f"changed path must be a non-empty string, got {raw!r}")
        low = raw.strip().lower()
        for tag, markers in _SURFACE_MARKERS.items():
            if any(marker in low for marker in markers):
                tags.add(tag)
    return frozenset(tags)


def _selection_decisions(
    selected_surface: str | None, surface_evidence: Mapping[str, Sequence[object]],
    *, risk_tier: str,
) -> tuple[dict, ...]:
    decisions = []
    for lens in LENSES:
        surface = next(iter(lens.risk_surfaces))
        references = list(surface_evidence.get(surface) or [])
        included = selected_surface == surface and risk_tier == "high"
        if risk_tier == "low":
            reason = "omitted: low-risk missions keep the existing binding review only"
        elif included:
            reason = (f"included: supported {surface} impact is highest under "
                      "the fixed selection priority")
        elif references:
            reason = (f"omitted: supported {surface} impact is lower than the "
                      f"selected {selected_surface} surface")
        else:
            reason = f"omitted: no supported {surface} impact evidence"
        decisions.append({
            "lens_id": lens.id,
            "included": included,
            "reason": reason,
            "evidence_references": references,
        })
    return tuple(decisions)


def _dossier_surface_evidence(projection: Mapping[str, object]) -> dict[str, list]:
    result = {surface: [] for surface in _SELECTION_PRIORITY}
    groups = projection.get("groups")
    if not isinstance(groups, Mapping):
        return result
    for group_name, surface in _GROUP_SURFACES.items():
        group = groups.get(group_name)
        if not isinstance(group, Mapping) or not _sequence(group.get("items")):
            continue
        result[surface].extend(_sequence(group.get("evidence_links")))
    return result


def _architecture_protection_evidence(
    projection: Mapping[str, object], changed_paths: Sequence[str],
) -> list[dict]:
    """Return declared protected-path matches; unknown facts add nothing."""
    evidence = []
    facts = projection.get("facts")
    if not isinstance(facts, Sequence):
        return evidence
    for fact in facts:
        if (not isinstance(fact, Mapping)
                or fact.get("status") != "declared"
                or fact.get("category") != "protected_surfaces"):
            continue
        values = fact.get("value")
        if (not isinstance(values, Sequence)
                or isinstance(values, (str, bytes))):
            continue
        patterns = [item for item in values if isinstance(item, str)]
        for path in changed_paths:
            if any(fnmatch.fnmatchcase(path, pattern) for pattern in patterns):
                evidence.append({
                    "path": path, "architecture_fact": fact.get("id"),
                    "source": fact.get("source"),
                })
    return evidence


def select_lenses(
    risk_tier: str, changed_paths: Sequence[str] | None = None, *,
    impact_dossier: Mapping[str, object] | None = None,
    repository: Mapping[str, object] | None = None,
    architecture_projection: Mapping[str, object] | None = None,
) -> LensSelection:
    """Deterministically select the non-binding lens(es) for one mission.

    A low-risk mission selects none, keeping exactly the existing
    independent binding review. A high-risk mission selects exactly one --
    the highest-priority surface actually present among ``changed_paths``.
    Repeated calls on identical inputs return the identical ordered result.
    """
    if risk_tier not in RISK_TIERS:
        raise ReviewLensError(f"unknown risk_tier {risk_tier!r}")
    if architecture_projection is not None:
        try:
            require_projection_binding(
                architecture_projection, repository or {})
        except ValueError as exc:
            raise ReviewLensError(str(exc)) from exc
    if impact_dossier is not None:
        if changed_paths is not None:
            raise ReviewLensError(
                "select_lenses accepts changed_paths or impact_dossier, not both")
        projection = project_impact_dossier(
            impact_dossier, repository=repository)
        if projection["freshness"]["status"] != "current":
            raise ReviewLensError("impact_dossier is stale")
        surface_evidence = _dossier_surface_evidence(projection)
        tags = frozenset(
            surface for surface, evidence in surface_evidence.items() if evidence)
        source = "impact_dossier"
    else:
        tags = infer_changed_surfaces(changed_paths or [])
        surface_evidence = {
            surface: [path for path in changed_paths or []
                      if surface in infer_changed_surfaces([path])]
            for surface in _SELECTION_PRIORITY
        }
        source = "changed_paths"
    if architecture_projection is not None:
        candidate_paths = list(changed_paths or [])
        if not candidate_paths and impact_dossier is not None:
            dossier, _, _ = _dossier_payload(impact_dossier)
            source_layer = (dossier.get("layers") or {}).get(
                "source_consumers") or {}
            source_facts = source_layer.get("facts") or {}
            candidate_paths = [path for path, _ in _paths_with_links(
                source_facts)]
        protection = _architecture_protection_evidence(
            architecture_projection, candidate_paths)
        if protection:
            tags = frozenset({*tags, "security"})
            surface_evidence["security"].extend(protection)
            source = f"{source}+architecture_projection"
    selected_surface = None
    if risk_tier == "high":
        selected_surface = next(
            (surface for surface in _SELECTION_PRIORITY if surface in tags), None)
        if selected_surface is None:
            raise ReviewLensError("no candidate lens covers the observed changed surfaces")
    decisions = _selection_decisions(
        selected_surface, surface_evidence, risk_tier=risk_tier)
    if risk_tier == "low":
        return LensSelection(
            (), decisions=decisions, source=source,
            architecture_projection=architecture_projection)
    for surface in _SELECTION_PRIORITY:
        if surface in tags:
            return LensSelection(
                (LENSES_BY_ID[_LENS_ID_BY_SURFACE[surface]],),
                decisions=decisions, source=source,
                architecture_projection=architecture_projection)
    raise ReviewLensError("no candidate lens covers the observed changed surfaces")


# ---------------------------------------------------------------------------
# Bounded evidence projection -- no executor material, ever
# ---------------------------------------------------------------------------

MISSION_LENS_FIELDS = (
    "goal", "outcome", "included_scope", "excluded_scope", "writable_paths",
    "success_criteria", "mission_class", "risk_tier",
)
EVIDENCE_ITEM_FIELDS = ("evidence_id", "kind", "content")

_FORBIDDEN_LENS_MARKERS: frozenset[str] = frozenset({
    "executorprompt", "executorprompts", "executormessage",
    "executormessages", "executornotes", "executorrationale",
    "executorreasoning", "prompt", "prompts", "message", "messages",
    "conversation", "transcript", "reasoning", "thinking",
    "chainofthought", "selfassessment", "persuasion", "notestoreviewer",
    "rationalefromexecutor", "systemprompt",
})


def _squash(key: str) -> str:
    return "".join(ch for ch in key.lower() if ch.isalnum())


def _scan_for_executor_material(value: object, *, where: str) -> None:
    """Fail closed the moment any key under ``value`` names forbidden material."""
    if isinstance(value, Mapping):
        for raw_key, sub in value.items():
            key = str(raw_key)
            if _squash(key) in _FORBIDDEN_LENS_MARKERS:
                raise LensContaminationError(
                    f"{where}.{key} would carry executor material into a review lens")
            _scan_for_executor_material(sub, where=f"{where}.{key}")
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            _scan_for_executor_material(item, where=f"{where}[{index}]")


def _require_text(value: object, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ReviewLensError(f"{label} must be a non-empty string")
    return value


def _mission_view(mission: Mapping[str, object]) -> dict:
    if not isinstance(mission, Mapping):
        raise ReviewLensError("mission must be a mapping")
    # Scan the FULL mission before projecting: a caller handing in a
    # contaminated Mission object must fail closed, not have the
    # contamination silently dropped by the field allowlist below.
    _scan_for_executor_material(mission, where="mission")
    missing = [field for field in MISSION_LENS_FIELDS if field not in mission]
    if missing:
        raise ReviewLensError(f"mission missing required lens fields {sorted(missing)}")
    return {field: mission[field] for field in MISSION_LENS_FIELDS}


def _evidence_view(items: Sequence[Mapping[str, object]], *, where: str) -> list[dict]:
    if not isinstance(items, Sequence) or isinstance(items, (str, bytes)):
        raise ReviewLensError(f"{where} must be a sequence of evidence items")
    checked: list[dict] = []
    for index, item in enumerate(items):
        label = f"{where}[{index}]"
        if not isinstance(item, Mapping):
            raise ReviewLensError(f"{label} must be a mapping")
        keys = set(item)
        missing = sorted(set(EVIDENCE_ITEM_FIELDS) - keys)
        extra = sorted(keys - set(EVIDENCE_ITEM_FIELDS))
        if missing:
            raise ReviewLensError(f"{label} missing {missing}")
        if extra:
            raise ReviewLensError(f"{label} has unexpected fields {extra}")
        entry = {
            "evidence_id": _require_text(item["evidence_id"], f"{label}.evidence_id"),
            "kind": _require_text(item["kind"], f"{label}.kind"),
            "content": _require_text(item["content"], f"{label}.content"),
        }
        _scan_for_executor_material(entry, where=label)
        checked.append(entry)
    return checked


def build_lens_request(
    lens: Lens,
    mission: Mapping[str, object],
    candidate_evidence: Sequence[Mapping[str, object]],
    verification_evidence: Sequence[Mapping[str, object]],
) -> dict:
    """The exact, bounded input one non-binding lens receives.

    Carries the lens's identity, the approved Mission's declared fields, and
    the observed candidate/verification evidence -- nothing an executor
    said about itself. Raises before returning anything if forbidden
    material is present anywhere in the inputs.
    """
    if lens.id not in LENSES_BY_ID:
        raise ReviewLensError(f"unknown lens {lens.id!r}")
    payload = {
        "lens_id": lens.id,
        "lens_label": lens.label,
        "lens_focus": lens.focus,
        "mission": _mission_view(mission),
        "candidate_evidence": _evidence_view(candidate_evidence, where="candidate_evidence"),
        "verification_evidence": _evidence_view(verification_evidence, where="verification_evidence"),
    }
    return {**payload, "request_digest": content_digest(payload)}


# ---------------------------------------------------------------------------
# Findings -- anchored, evidenced, uncertain, classified
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class LensFinding:
    """One lens's claim about one file/chunk, with its evidence intact."""

    lens_id: str
    file: str
    chunk: str
    evidence: str
    uncertainty: str
    classification: str

    def __post_init__(self) -> None:
        if self.lens_id not in LENSES_BY_ID:
            raise ReviewLensError(f"unknown lens {self.lens_id!r}")
        _require_text(self.file, "finding.file")
        _require_text(self.chunk, "finding.chunk")
        _require_text(self.evidence, "finding.evidence")
        if self.uncertainty not in UNCERTAINTY_LEVELS:
            raise ReviewLensError(f"finding.uncertainty must be one of {sorted(UNCERTAINTY_LEVELS)}")
        if self.classification not in CLASSIFICATIONS:
            raise ReviewLensError(f"finding.classification must be one of {sorted(CLASSIFICATIONS)}")

    @property
    def anchor(self) -> tuple[str, str]:
        return (self.file, self.chunk)

    @property
    def digest(self) -> str:
        return content_digest({
            "lens_id": self.lens_id, "file": self.file, "chunk": self.chunk,
            "evidence": self.evidence, "uncertainty": self.uncertainty,
            "classification": self.classification,
        })

    def as_dict(self) -> dict:
        return {
            "lens_id": self.lens_id, "file": self.file, "chunk": self.chunk,
            "evidence": self.evidence, "uncertainty": self.uncertainty,
            "classification": self.classification,
        }


def build_finding(payload: Mapping[str, object]) -> LensFinding:
    if not isinstance(payload, Mapping):
        raise ReviewLensError("finding payload must be a mapping")
    required = {"lens_id", "file", "chunk", "evidence", "uncertainty", "classification"}
    missing = required - set(payload)
    if missing:
        raise ReviewLensError(f"finding payload missing {sorted(missing)}")
    return LensFinding(
        lens_id=str(payload["lens_id"]), file=str(payload["file"]),
        chunk=str(payload["chunk"]), evidence=str(payload["evidence"]),
        uncertainty=str(payload["uncertainty"]),
        classification=str(payload["classification"]),
    )


def dedupe_findings(findings: Sequence[LensFinding]) -> tuple[LensFinding, ...]:
    """Collapse byte-identical findings; keep conflicting conclusions apart.

    Two findings collapse only when every field (evidence, uncertainty,
    classification included) matches exactly. Findings that share a
    file/chunk anchor but disagree on evidence, uncertainty or
    classification are conflicting conclusions and both survive, each with
    its own evidence and uncertainty intact. Output order is canonical and
    independent of input order.
    """
    kept: dict[str, LensFinding] = {}
    for finding in findings:
        kept.setdefault(finding.digest, finding)
    return tuple(sorted(
        kept.values(),
        key=lambda f: (f.file, f.chunk, f.classification, f.evidence, f.uncertainty, f.lens_id),
    ))


# ---------------------------------------------------------------------------
# Final fixture selector -- preserve the binding verdict, never let a lens vote
# ---------------------------------------------------------------------------

_VENDOR_PREFIXES: tuple[tuple[str, str], ...] = (
    ("claude", "anthropic"), ("anthropic", "anthropic"),
    ("codex", "openai"), ("gpt", "openai"), ("openai", "openai"),
    ("gemini", "google"), ("google", "google"),
    ("grok", "xai"), ("xai", "xai"),
    ("kimi", "moonshot"), ("moonshot", "moonshot"),
    ("opencode", "opencode"), ("muse", "muse"),
)


def vendor_of(engine: str) -> str:
    """The provider vendor an engine name belongs to, for independence checks."""
    if not isinstance(engine, str) or not engine.strip():
        raise ReviewLensError("engine must be a non-empty string")
    low = engine.strip().lower()
    for prefix, vendor in _VENDOR_PREFIXES:
        if low.startswith(prefix):
            return vendor
    return low


def _binding_fields(binding_verdict: object) -> tuple[bool, tuple[str, ...], str | None]:
    if isinstance(binding_verdict, Mapping):
        approve = binding_verdict.get("approve")
        blockers = binding_verdict.get("blockers")
        reviewer_engine = binding_verdict.get("reviewer_engine")
    else:
        approve = getattr(binding_verdict, "approve", None)
        blockers = getattr(binding_verdict, "blockers", None)
        reviewer_engine = getattr(binding_verdict, "reviewer_engine", None)
    if not isinstance(approve, bool):
        raise ReviewLensError("binding verdict must carry a boolean approve")
    if blockers is None:
        blockers = ()
    if not isinstance(blockers, (list, tuple)):
        raise ReviewLensError("binding verdict blockers must be a list")
    return approve, tuple(str(b) for b in blockers), reviewer_engine


@dataclass(frozen=True)
class FixtureReviewResult:
    """One fixture mission's final, binding-preserving review result."""

    approve: bool
    blockers: tuple[str, ...]
    binding_reviewer_engine: str
    binding_reviewer_vendor: str
    executor_vendor: str
    lens_ids: tuple[str, ...]
    lens_findings: tuple[LensFinding, ...]


def select_fixture_result(
    binding_verdict: object,
    *,
    executor_engine: str,
    lens_findings: Sequence[LensFinding] = (),
) -> FixtureReviewResult:
    """Combine a binding verdict with advisory lens findings, for a fixture.

    The returned ``approve``/``blockers`` are exactly ``binding_verdict``'s
    own fields -- no lens finding, however classified, ever changes them,
    creates quorum, or gets counted as a vote. Independence is checked
    solely between the binding reviewer's vendor and the executor's vendor;
    a lens run under any vendor (even one distinct from the executor's) has
    no bearing on that check.
    """
    approve, blockers, reviewer_engine = _binding_fields(binding_verdict)
    if not isinstance(reviewer_engine, str) or not reviewer_engine.strip():
        raise ReviewLensError("binding verdict has no reviewer_engine to check independence against")
    binding_vendor = vendor_of(reviewer_engine)
    executor_vendor = vendor_of(executor_engine)
    if binding_vendor == executor_vendor:
        raise ProviderIndependenceError(
            f"binding reviewer vendor {binding_vendor!r} matches executor vendor "
            f"{executor_vendor!r}; a non-binding lens cannot establish independence"
        )
    deduped = dedupe_findings(lens_findings)
    lens_ids = tuple(sorted({finding.lens_id for finding in deduped}))
    return FixtureReviewResult(
        approve=approve, blockers=blockers,
        binding_reviewer_engine=reviewer_engine,
        binding_reviewer_vendor=binding_vendor, executor_vendor=executor_vendor,
        lens_ids=lens_ids, lens_findings=deduped,
    )


# ---------------------------------------------------------------------------
# The cumulative candidate-lineage finding frontier
# ---------------------------------------------------------------------------
#
# A binding review of a repair round needs to know what the previous round
# found. Without that, every round starts from zero: a defect that was never
# fixed looks new, a defect that was fixed looks unresolved, and nobody can
# say whether the candidate is converging.
#
# The frontier is the answer. One frontier belongs to one binding Review at
# one exact candidate head. It carries every finding the lineage has ever
# produced, each with a stable identity, and each with a disposition that
# says what this round observed about it. Cleared and superseded findings
# stay in the record as history; they never come back as current blockers.

FRONTIER_SCHEMA = "review-finding-frontier.v1"

# What this round observed about one prior finding.
#   unresolved       still present at this head
#   cleared          no longer present at this head
#   regressed        cleared (or superseded) earlier, present again now
#   superseded       replaced by another finding, named in superseded_by
#   newly_discovered first observed at this head
FINDING_DISPOSITIONS = frozenset({
    "unresolved", "cleared", "regressed", "superseded", "newly_discovered",
})
CURRENT_DISPOSITIONS = frozenset({
    "unresolved", "regressed", "newly_discovered"})
HISTORICAL_DISPOSITIONS = frozenset({"cleared", "superseded"})

# Who observed the finding. Only a binding review's own legal blocker can
# ever block delivery; an advisory item (a lens, or a reviewer's non-blocking
# finding) is recorded and never selected.
FINDING_SOURCES = frozenset({"binding_review", "advisory"})

# The fixed lens risk surfaces, reused verbatim, plus two the surfaces do not
# cover: a proof/threshold judgment, and an anchor-free finding.
FINDING_CATEGORIES = frozenset({*_LENS_ID_BY_SURFACE, "proof", "unclassified"})
FINDING_SEVERITIES = SEVERITIES

FINDING_FIELDS = (
    "identity", "category", "severity", "classification", "source", "claim",
    "file", "chunk", "evidence", "first_seen_review", "first_seen_round",
    "disposition", "superseded_by", "candidate_head",
)
# superseded_by is the one optional field: it is required exactly when the
# disposition is "superseded" and forbidden otherwise.
REQUIRED_FINDING_FIELDS = tuple(
    name for name in FINDING_FIELDS if name != "superseded_by")

UNANCHORED_FILE = "unanchored"
MAX_FRONTIER_PROMPT_FINDINGS = 40

_IDENTITY_TAG = re.compile(r"\[F-([0-9a-f]{12})\]")
_HEX = frozenset("0123456789abcdef")


class FrontierError(ReviewLensError):
    """A frontier input does not describe a legal finding frontier."""

    code = "frontier.invalid"

    def __init__(self, detail: str) -> None:
        super().__init__(f"{self.code}: {detail}")


class MalformedFindingError(FrontierError):
    """A finding record is missing a required field or carries an illegal one."""

    code = "frontier.malformed_finding"


class MissingDispositionError(FrontierError):
    """A prior finding was never disposed of by this round."""

    code = "frontier.missing_disposition"


class ConflictingFindingError(FrontierError):
    """One identity carries two different records."""

    code = "frontier.conflicting_identity"


class FrontierHeadBindingError(FrontierError):
    """Frontier data is bound to a candidate head other than the reviewed one."""

    code = "frontier.head_binding"


def _require_candidate_head(value: object, label: str) -> str:
    text = value if isinstance(value, str) else ""
    if not 7 <= len(text) <= 64 or set(text) - _HEX:
        raise FrontierHeadBindingError(
            f"{label} must be a lowercase hex candidate head, got {value!r}")
    return text


def normalize_claim(text: object) -> str:
    """The lineage-stable form of a finding's claim.

    Case, whitespace, and any echoed ``[F-...]`` identity tag are dropped, so
    the same claim restated in a later round resolves to the same identity
    even when the reviewer reformats it.
    """
    return " ".join(_IDENTITY_TAG.sub(" ", str(text)).lower().split())


def echoed_identities(text: object) -> tuple[str, ...]:
    """Every ``[F-...]`` lineage tag a reviewer echoed in one string."""
    return tuple(f"F-{match}" for match in _IDENTITY_TAG.findall(str(text)))


def finding_identity(
    *, category: str, source: str, file: str, chunk: str, claim: str,
) -> str:
    """The identity one finding keeps across every repair round.

    Derived only from lineage-stable material: the category, who observed it,
    its evidence anchor, and its normalized claim. The candidate head, the
    round, the severity, the evidence text, and the disposition all move
    between rounds and are deliberately excluded.
    """
    normalized = normalize_claim(claim)
    if not normalized:
        raise MalformedFindingError("finding.claim must carry text")
    digest = content_digest({
        "category": str(category), "source": str(source), "file": str(file),
        "chunk": str(chunk), "claim": normalized,
    })
    return "F-" + digest[len("sha256:"):][:12]


@dataclass(frozen=True)
class FrontierFinding:
    """One finding, at one candidate head, with its lineage intact."""

    identity: str
    category: str
    severity: str
    classification: str
    source: str
    claim: str
    file: str
    chunk: str
    evidence: str
    first_seen_review: str
    first_seen_round: int
    disposition: str
    candidate_head: str
    superseded_by: str | None = None

    def __post_init__(self) -> None:
        for name in ("claim", "file", "chunk", "evidence",
                     "first_seen_review"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise MalformedFindingError(
                    f"finding.{name} must be a non-empty string")
        for name, allowed in (
            ("category", FINDING_CATEGORIES), ("severity", FINDING_SEVERITIES),
            ("classification", CLASSIFICATIONS), ("source", FINDING_SOURCES),
            ("disposition", FINDING_DISPOSITIONS),
        ):
            value = getattr(self, name)
            if value not in allowed:
                raise MalformedFindingError(
                    f"finding.{name} must be one of {sorted(allowed)}, "
                    f"got {value!r}")
        if (not isinstance(self.first_seen_round, int)
                or isinstance(self.first_seen_round, bool)
                or self.first_seen_round < 1):
            raise MalformedFindingError(
                "finding.first_seen_round must be a positive integer")
        _require_candidate_head(self.candidate_head, "finding.candidate_head")
        expected = finding_identity(
            category=self.category, source=self.source, file=self.file,
            chunk=self.chunk, claim=self.claim)
        if self.identity != expected:
            raise MalformedFindingError(
                f"finding.identity {self.identity!r} does not match its "
                f"lineage (expected {expected!r})")
        if self.disposition == "superseded":
            if not isinstance(self.superseded_by, str) or not self.superseded_by:
                raise MalformedFindingError(
                    "a superseded finding must name superseded_by")
            if self.superseded_by == self.identity:
                raise MalformedFindingError(
                    "a finding cannot supersede itself")
        elif self.superseded_by is not None:
            raise MalformedFindingError(
                "superseded_by belongs only to a superseded finding")

    @property
    def lineage(self) -> dict:
        """The fields the identity is derived from."""
        return {
            "category": self.category, "source": self.source,
            "file": self.file, "chunk": self.chunk,
            "claim": normalize_claim(self.claim),
        }

    @property
    def is_current(self) -> bool:
        return self.disposition in CURRENT_DISPOSITIONS

    @property
    def blocks(self) -> bool:
        """A current, legal, binding finding — the only kind that blocks."""
        return (self.is_current and self.source == "binding_review"
                and self.classification == "legal_blocker")

    def as_dict(self) -> dict:
        return {name: getattr(self, name) for name in FINDING_FIELDS}

    def statement(self) -> str:
        """The blocker line a later round can echo back by identity."""
        return f"[{self.identity}] {self.file}: {self.claim}"


def build_finding_record(
    payload: Mapping[str, object], *, where: str = "finding",
) -> FrontierFinding:
    """Validate one finding record exactly, or fail closed."""
    if not isinstance(payload, Mapping):
        raise MalformedFindingError(f"{where} must be a mapping")
    missing = sorted(set(REQUIRED_FINDING_FIELDS) - set(payload))
    if missing:
        raise MalformedFindingError(f"{where} missing {missing}")
    extra = sorted(set(payload) - set(FINDING_FIELDS))
    if extra:
        raise MalformedFindingError(f"{where} has unexpected fields {extra}")
    return FrontierFinding(**{
        name: payload.get(name) for name in FINDING_FIELDS})


@dataclass(frozen=True)
class FindingFrontier:
    """One validated frontier: one round, one exact head, one legal set."""

    round: int
    candidate_head: str
    review: str
    findings: tuple[FrontierFinding, ...]
    lens_focus: tuple[dict, ...] = ()
    prior_round: int | None = None
    prior_candidate_head: str | None = None
    prior_digest: str | None = None

    @property
    def by_identity(self) -> dict[str, FrontierFinding]:
        return {finding.identity: finding for finding in self.findings}

    @property
    def current_blockers(self) -> tuple[FrontierFinding, ...]:
        return tuple(finding for finding in self.findings if finding.blocks)

    def disposition_counts(self) -> dict[str, int]:
        counts = {name: 0 for name in sorted(FINDING_DISPOSITIONS)}
        for finding in self.findings:
            counts[finding.disposition] += 1
        return counts

    def as_dict(self) -> dict:
        body = {
            "schema": FRONTIER_SCHEMA,
            "round": self.round,
            "candidate_head": self.candidate_head,
            "review": self.review,
            "prior_round": self.prior_round,
            "prior_candidate_head": self.prior_candidate_head,
            "prior_digest": self.prior_digest,
            "lens_focus": [dict(item) for item in self.lens_focus],
            "findings": [finding.as_dict() for finding in self.findings],
            "current_blocker_identities": [
                finding.identity for finding in self.current_blockers],
            "disposition_counts": self.disposition_counts(),
        }
        return {**body, "digest": content_digest(body)}


def _canonical_order(finding: FrontierFinding) -> tuple:
    """Canonical, input-order-independent ordering for one frontier."""
    return (finding.file, finding.chunk, finding.category,
            finding.classification, finding.identity)


def _prior_findings(prior: object) -> tuple[dict[str, FrontierFinding], int, str, str | None]:
    """Re-validate a prior frontier and return its findings by identity."""
    if prior is None:
        return {}, 0, "", None
    if isinstance(prior, FindingFrontier):
        prior = prior.as_dict()
    if not isinstance(prior, Mapping):
        raise FrontierError("prior frontier must be a mapping")
    if prior.get("schema") != FRONTIER_SCHEMA:
        raise FrontierError(
            f"prior frontier schema must be {FRONTIER_SCHEMA!r}")
    prior_round = prior.get("round")
    if (not isinstance(prior_round, int) or isinstance(prior_round, bool)
            or prior_round < 1):
        raise FrontierError("prior frontier round must be a positive integer")
    prior_head = _require_candidate_head(
        prior.get("candidate_head"), "prior frontier candidate_head")
    raw = prior.get("findings")
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
        raise FrontierError("prior frontier findings must be a sequence")
    found: dict[str, FrontierFinding] = {}
    for index, item in enumerate(raw):
        finding = build_finding_record(
            item, where=f"prior frontier findings[{index}]")
        if finding.candidate_head != prior_head:
            raise FrontierHeadBindingError(
                f"prior finding {finding.identity} is bound to "
                f"{finding.candidate_head!r}, not the prior head "
                f"{prior_head!r}")
        existing = found.get(finding.identity)
        if existing is not None and existing.as_dict() != finding.as_dict():
            raise ConflictingFindingError(
                f"prior identity {finding.identity} carries two records")
        found[finding.identity] = finding
    digest = prior.get("digest")
    return found, prior_round, prior_head, (
        str(digest) if isinstance(digest, str) else None)


def build_frontier(
    *, round_number: int, candidate_head: str, review: str,
    findings: Sequence[Mapping[str, object]], prior: object = None,
    lens_focus: Sequence[Mapping[str, object]] = (),
) -> FindingFrontier:
    """Validate one complete frontier for one exact candidate head.

    Fails closed, with a named error, on a malformed finding, an incomplete
    set of prior dispositions, two conflicting records for one identity, or
    any finding bound to a head other than ``candidate_head``.
    """
    prior_by_identity, prior_round, prior_head, prior_digest = _prior_findings(
        prior)
    if (not isinstance(round_number, int) or isinstance(round_number, bool)
            or round_number < 1):
        raise FrontierError("round_number must be a positive integer")
    if round_number != prior_round + 1:
        raise FrontierError(
            f"round {round_number} does not follow prior round {prior_round}")
    head = _require_candidate_head(candidate_head, "candidate_head")
    if not isinstance(review, str) or not review.strip():
        raise FrontierError("review must be a non-empty Review reference")
    if not isinstance(findings, Sequence) or isinstance(findings, (str, bytes)):
        raise FrontierError("findings must be a sequence of finding records")

    kept: dict[str, FrontierFinding] = {}
    for index, item in enumerate(findings):
        finding = build_finding_record(item, where=f"findings[{index}]")
        if finding.candidate_head != head:
            raise FrontierHeadBindingError(
                f"finding {finding.identity} is bound to "
                f"{finding.candidate_head!r}, not the reviewed head {head!r}")
        existing = kept.get(finding.identity)
        if existing is not None and existing.as_dict() != finding.as_dict():
            raise ConflictingFindingError(
                f"identity {finding.identity} carries two different records")
        prior_finding = prior_by_identity.get(finding.identity)
        _check_lineage(finding, prior_finding, round_number=round_number,
                       review=review)
        kept[finding.identity] = finding

    undisposed = sorted(set(prior_by_identity) - set(kept))
    if undisposed:
        raise MissingDispositionError(
            f"round {round_number} left prior findings undisposed: "
            f"{undisposed}")
    for finding in kept.values():
        if (finding.superseded_by is not None
                and finding.superseded_by not in kept):
            raise MalformedFindingError(
                f"finding {finding.identity} is superseded by "
                f"{finding.superseded_by!r}, which this frontier does not "
                "carry")
    return FindingFrontier(
        round=round_number, candidate_head=head, review=review,
        findings=tuple(sorted(kept.values(), key=_canonical_order)),
        lens_focus=tuple(dict(item) for item in lens_focus),
        prior_round=prior_round or None,
        prior_candidate_head=prior_head or None,
        prior_digest=prior_digest,
    )


def _check_lineage(
    finding: FrontierFinding, prior: FrontierFinding | None, *,
    round_number: int, review: str,
) -> None:
    """One finding's disposition and first-seen fields against its lineage."""
    if prior is None:
        if finding.disposition != "newly_discovered":
            raise MalformedFindingError(
                f"finding {finding.identity} has no prior record, so its "
                f"disposition must be newly_discovered, not "
                f"{finding.disposition!r}")
        if finding.first_seen_round != round_number:
            raise MalformedFindingError(
                f"newly discovered finding {finding.identity} must be first "
                f"seen in round {round_number}")
        if finding.first_seen_review != review:
            raise MalformedFindingError(
                f"newly discovered finding {finding.identity} must name this "
                "Review as first seen")
        return
    if finding.disposition == "newly_discovered":
        raise MalformedFindingError(
            f"finding {finding.identity} already exists in the prior "
            "frontier, so it cannot be newly discovered")
    if (finding.first_seen_review != prior.first_seen_review
            or finding.first_seen_round != prior.first_seen_round):
        raise ConflictingFindingError(
            f"finding {finding.identity} changed its first-seen Review or "
            "round")
    if finding.lineage != prior.lineage:
        raise ConflictingFindingError(
            f"finding {finding.identity} changed its lineage fields")
    if (finding.disposition == "regressed"
            and prior.disposition not in HISTORICAL_DISPOSITIONS):
        raise MalformedFindingError(
            f"finding {finding.identity} cannot regress from prior "
            f"disposition {prior.disposition!r}")


def advance_frontier(
    *, candidate_head: str, review: str,
    observed: Sequence[Mapping[str, object]], prior: object = None,
    lens_focus: Sequence[Mapping[str, object]] = (),
) -> FindingFrontier:
    """Derive the next complete frontier from what this round observed.

    ``observed`` describes only what the review saw at this head. Every prior
    finding it does not mention is carried forward as cleared (a superseded
    finding stays superseded), so the returned frontier always disposes of
    every prior finding. A prior finding that reappears keeps its identity and
    becomes unresolved, or regressed when it had already left the blocker set.

    Two observations that resolve to one identity collapse to the
    lexicographically smallest record, so the result never depends on input
    order.
    """
    prior_by_identity, prior_round, _, _ = _prior_findings(prior)
    round_number = prior_round + 1
    head = _require_candidate_head(candidate_head, "candidate_head")
    records: dict[str, dict] = {}
    for index, item in enumerate(observed):
        record = _observed_record(
            item, where=f"observed[{index}]", head=head, review=review,
            round_number=round_number, prior_by_identity=prior_by_identity)
        existing = records.get(record["identity"])
        if existing is None or _record_order(record) < _record_order(existing):
            records[record["identity"]] = record
    for identity, finding in prior_by_identity.items():
        if identity in records:
            continue
        records[identity] = replace(
            finding, candidate_head=head,
            disposition=("superseded" if finding.disposition == "superseded"
                         else "cleared"),
            superseded_by=(finding.superseded_by
                           if finding.disposition == "superseded" else None),
        ).as_dict()
    return build_frontier(
        round_number=round_number, candidate_head=head, review=review,
        findings=list(records.values()), prior=prior, lens_focus=lens_focus)


def _record_order(record: Mapping[str, object]) -> tuple:
    return tuple(str(record.get(name)) for name in FINDING_FIELDS)


def _observed_record(
    item: Mapping[str, object], *, where: str, head: str, review: str,
    round_number: int, prior_by_identity: Mapping[str, FrontierFinding],
) -> dict:
    """One observation, resolved onto its lineage and given a disposition."""
    if not isinstance(item, Mapping):
        raise MalformedFindingError(f"{where} must be a mapping")
    unexpected = sorted(set(item) - set(FINDING_FIELDS))
    if unexpected:
        raise MalformedFindingError(f"{where} has unexpected fields {unexpected}")
    claimed = item.get("identity")
    prior = (prior_by_identity.get(claimed)
             if isinstance(claimed, str) else None)
    if prior is not None:
        lineage = prior.lineage
        claim, first_review = prior.claim, prior.first_seen_review
        first_round, identity = prior.first_seen_round, prior.identity
    else:
        missing = sorted(
            {"category", "source", "file", "chunk", "claim"} - set(item))
        if missing:
            raise MalformedFindingError(f"{where} missing {missing}")
        lineage = {name: str(item[name])
                   for name in ("category", "source", "file", "chunk")}
        claim = str(item["claim"])
        identity = finding_identity(claim=claim, **lineage)
        prior = prior_by_identity.get(identity)
        first_review = (prior.first_seen_review if prior is not None else review)
        first_round = (prior.first_seen_round if prior is not None
                       else round_number)
    disposition = item.get("disposition")
    if disposition is None:
        if prior is None:
            disposition = "newly_discovered"
        elif prior.disposition in HISTORICAL_DISPOSITIONS:
            disposition = "regressed"
        else:
            disposition = "unresolved"
    record = {
        "identity": identity,
        "severity": item.get(
            "severity", prior.severity if prior is not None else "medium"),
        "classification": item.get(
            "classification",
            prior.classification if prior is not None else "advisory"),
        "claim": claim,
        "evidence": item.get(
            "evidence", prior.evidence if prior is not None else claim),
        "first_seen_review": first_review,
        "first_seen_round": first_round,
        "disposition": disposition,
        "superseded_by": item.get("superseded_by"),
        "candidate_head": head,
        **{name: lineage[name]
           for name in ("category", "source", "file", "chunk")},
    }
    return build_finding_record(record, where=where).as_dict()


def select_current_blockers(frontier: object) -> tuple[FrontierFinding, ...]:
    """The one deterministic, deduplicated current binding blocker set.

    Only a current (unresolved, regressed, or newly discovered) legal blocker
    observed by the binding review is returned. A cleared or superseded
    finding stays in the frontier as history but never comes back here, and no
    advisory finding — from a lens or from a reviewer's non-blocking findings
    list — ever enters this set.
    """
    if not isinstance(frontier, FindingFrontier):
        frontier = _frontier_from_mapping(frontier)
    return frontier.current_blockers


def current_blocker_statements(frontier: object) -> tuple[str, ...]:
    """The deduplicated blocker lines for the current set, in canonical order."""
    seen: dict[str, None] = {}
    for finding in select_current_blockers(frontier):
        seen.setdefault(finding.statement(), None)
    return tuple(seen)


def _frontier_from_mapping(value: object) -> FindingFrontier:
    """Rebuild a frontier from its recorded payload, re-validating it."""
    findings, round_number, head, _ = _prior_findings(value)
    payload = value if isinstance(value, Mapping) else {}
    review = payload.get("review")
    prior_digest = payload.get("prior_digest")
    return FindingFrontier(
        round=round_number, candidate_head=head,
        review=str(review) if isinstance(review, str) and review else "unknown",
        findings=tuple(sorted(findings.values(), key=_canonical_order)),
        lens_focus=tuple(
            dict(item) for item in _sequence(payload.get("lens_focus"))
            if isinstance(item, Mapping)),
        prior_round=payload.get("prior_round"),
        prior_candidate_head=payload.get("prior_candidate_head"),
        prior_digest=(prior_digest if isinstance(prior_digest, str) else None),
    )


def lens_focus_for(
    mission: Mapping[str, object], changed_paths: Sequence[str],
) -> tuple[dict, ...]:
    """The selected risk-lens focus a repair review is told to look through.

    Reuses the existing fixed selection unchanged: a low-risk mission selects
    none, a high-risk mission exactly one. Focus text is context for the
    reviewer's own reading; it carries no blocking authority.
    """
    if not isinstance(mission, Mapping):
        return ()
    try:
        selection = select_lenses(
            str(mission.get("risk_tier") or ""), list(changed_paths or []))
    except ReviewLensError:
        return ()
    return tuple(
        {"lens_id": lens.id, "label": lens.label, "focus": lens.focus}
        for lens in selection)


def frontier_prompt_view(
    prior: object, *, lens_focus: Sequence[Mapping[str, object]] = (),
) -> dict | None:
    """The bounded prior-frontier view a later binding review receives.

    Returns None when there is no prior frontier, which keeps a first-round
    review packet exactly what it is today.
    """
    if prior is None:
        return None
    findings, prior_round, prior_head, digest = _prior_findings(prior)
    ordered = sorted(findings.values(), key=_canonical_order)
    shown = ordered[:MAX_FRONTIER_PROMPT_FINDINGS]
    return {
        "schema": FRONTIER_SCHEMA,
        "prior_round": prior_round,
        "next_round": prior_round + 1,
        "prior_candidate_head": prior_head,
        "prior_digest": digest,
        "prior_findings": [
            {
                "identity": finding.identity,
                "category": finding.category,
                "severity": finding.severity,
                "classification": finding.classification,
                "source": finding.source,
                "anchor": {"file": finding.file, "chunk": finding.chunk},
                "claim": finding.claim,
                "prior_disposition": finding.disposition,
                "first_seen_review": finding.first_seen_review,
                "first_seen_round": finding.first_seen_round,
            }
            for finding in shown
        ],
        "omitted_finding_count": len(ordered) - len(shown),
        "prior_current_blocker_identities": [
            finding.identity for finding in ordered if finding.blocks],
        "lens_focus": [dict(item) for item in lens_focus],
    }


# ---------------------------------------------------------------------------
# Turning one binding verdict into observed frontier findings
# ---------------------------------------------------------------------------
#
# The reviewer's response shape is unchanged: it still answers with blockers,
# findings, and notes. The mapping below is mechanical and documented, so a
# recorded frontier never claims the reviewer declared something it did not.
#   - a blocker is the binding review's own legal blocker
#   - a findings entry is advisory and can never block delivery
#   - severity follows that classification; it is not reviewer-declared

BINDING_BLOCKER_SEVERITY = "high"
ADVISORY_FINDING_SEVERITY = "low"
_PROOF_CLAIM_PREFIX = "score_threshold."


def anchor_path(text: object, candidate_paths: Sequence[str]) -> str:
    """The changed path one finding names, or ``UNANCHORED_FILE``.

    The longest named path wins, so ``a/b.py`` beats ``a`` when both appear;
    ties break lexicographically, so the answer never depends on input order.
    """
    haystack = str(text)
    named = sorted(
        (path for path in candidate_paths or ()
         if isinstance(path, str) and path and path in haystack),
        key=lambda path: (-len(path), path))
    return named[0] if named else UNANCHORED_FILE


def primary_finding_category(file: object, claim: object = "") -> str:
    """The one deterministic frontier category for one finding's anchor."""
    if normalize_claim(claim).startswith(_PROOF_CLAIM_PREFIX):
        return "proof"
    if not isinstance(file, str) or not file.strip() or file == UNANCHORED_FILE:
        return "unclassified"
    try:
        surfaces = infer_changed_surfaces([file])
    except ReviewLensError:
        return "unclassified"
    for surface in _SELECTION_PRIORITY:
        if surface in surfaces:
            return surface
    return "unclassified"


def observed_findings(
    *, blockers: Sequence[str] = (), findings: Sequence[str] = (),
    changed_paths: Sequence[str] = (), prior: object = None,
) -> tuple[dict, ...]:
    """What one binding verdict observed, in frontier observation shape.

    A reviewer that echoes a prior ``[F-...]`` identity tag keeps that
    lineage even if it rewords the claim; an untagged restatement of the same
    claim on the same anchor resolves to the same identity anyway.
    """
    prior_by_identity, _, _, _ = _prior_findings(prior)
    paths = [path for path in changed_paths or () if isinstance(path, str)]
    observed: list[dict] = []
    for group, source, classification, severity in (
        (blockers, "binding_review", "legal_blocker", BINDING_BLOCKER_SEVERITY),
        (findings, "advisory", "advisory", ADVISORY_FINDING_SEVERITY),
    ):
        for raw in group or ():
            claim = " ".join(str(raw).split())[:400] or "unspecified finding"
            echoed = [identity for identity in echoed_identities(claim)
                      if identity in prior_by_identity]
            if echoed:
                observed.append({
                    "identity": sorted(echoed)[0], "severity": severity,
                    "classification": classification, "evidence": claim,
                })
                continue
            file = anchor_path(claim, paths)
            observed.append({
                "category": primary_finding_category(file, claim),
                "source": source, "file": file,
                "chunk": ("changed_file" if file != UNANCHORED_FILE
                          else "candidate_diff"),
                "claim": claim, "severity": severity,
                "classification": classification, "evidence": claim,
            })
    return tuple(observed)
