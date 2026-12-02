"""Consumer-facing Library Knowledge projections over durable Memory records."""

from __future__ import annotations

from typing import Any, Iterator, Mapping

from .bundles import collect_mission_bundle
from .intent_trace import resolve_origin_idea
from .outcome import outcome_receipt
from .product_copy import consumer_title
from . import product_core
from .product_core import ProductError
from .service import MissionService
from .storage.node_reads import iter_select


LIBRARY_DEFAULT_LIMIT = product_core.DEFAULT_LIMIT
LIBRARY_MAX_LIMIT = product_core.MAX_LIMIT

_CATEGORY_LABELS = {
    "constraint": "Constraint",
    "decision": "Decision",
    "failure": "What we learned",
}
_VISUAL_ACCEPTANCE_KINDS = frozenset({
    "visual.accepted",
    "visual.accepted_into_library",
    "library.visual.accepted",
})
_GENERAL_ACCEPTANCE_KINDS = frozenset({
    "owner.accepted",
    "outcome.accepted",
    "mission.accepted",
})
_PROOF_LEVELS = (
    ("merged", "Merged", "merged"),
    ("deployed", "Deployed", "deployed"),
    ("verified", "Verified", "verified"),
)


class LibraryProductError(ProductError):
    pass


def _repository(scope: object) -> dict[str, str | None]:
    value = scope if isinstance(scope, Mapping) else {}
    return product_core.repository(value.get("repo_root"), value.get("slug"))


def project_knowledge(record: Mapping[str, Any]) -> dict[str, Any]:
    """Project one current Memory without inventing source or proof."""
    source_value = record.get("source")
    source = source_value if isinstance(source_value, Mapping) else {}
    source_id = str(source.get("node_id") or "") or None
    source_type = str(source.get("node_type") or "") or None
    source_build_id = str(source.get("mission_id") or "") or None
    kind = str(record.get("kind") or "")
    source_statement = str(record.get("statement") or "")
    return {
        "id": str(record.get("memory_id") or ""),
        "statement": consumer_title(
            source_statement, fallback="Untitled Knowledge"),
        "source_statement": source_statement,
        "detail": str(record.get("detail") or ""),
        "category": _CATEGORY_LABELS.get(kind, "Knowledge"),
        "repository": _repository(record.get("scope")),
        "tags": [str(tag) for tag in record.get("tags") or []],
        "recorded_at": record.get("created_at"),
        "provenance": {
            "creator": record.get("creator"),
            "source_id": source_id,
            "source_type": source_type,
            "source_build_id": source_build_id,
        },
    }


def _text(payload: Mapping[str, Any], *keys: str) -> str | None:
    for key in keys:
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _is_superseded(graph: Any, node_id: str) -> bool:
    return bool(graph.neighbors(
        node_id, edge_type="supersedes", direction="in"))


def _linked_node(graph: Any, node: Any, node_type: str) -> Any | None:
    for edge_type in ("receipt_of", "derived_from", "produced"):
        for direction in ("out", "in"):
            for _, linked in graph.neighbors(
                    node.id, edge_type=edge_type, direction=direction):
                if linked.type == node_type:
                    return linked
    return None


def _source_mission(graph: Any, acceptance: Any, visual: Any) -> Any | None:
    for payload in (acceptance.payload, visual.payload):
        mission_id = _text(
            payload, "source_build_id", "build_id", "mission_id", "mission")
        mission = graph.get(mission_id) if mission_id else None
        if mission is not None and mission.type == "Mission":
            return mission
    for node in (visual, acceptance):
        mission = _linked_node(graph, node, "Mission")
        if mission is not None:
            return mission
        run = _linked_node(graph, node, "Run")
        if run is not None:
            mission = _linked_node(graph, run, "Mission")
            if mission is not None:
                return mission
    return None


def _source_work(graph: Any, mission: Any) -> Any | None:
    """The mission's origin Work via the canonical intent_trace resolver,
    resolved to the idea chain's current head for display."""
    idea = resolve_origin_idea(graph, mission)
    return graph.head_of(idea.id) if idea is not None else None


def _proof(graph: Any, mission: Any | None) -> dict[str, Any]:
    claims: Mapping[str, Any] = {}
    if mission is not None:
        try:
            claims = outcome_receipt(
                graph, collect_mission_bundle(graph, mission.id),
            ).get("claims") or {}
        except (KeyError, TypeError, ValueError):
            claims = {}
    levels = product_core.claim_levels(claims, _PROOF_LEVELS)
    reached = [row["label"] for row in levels if row["status"] == "confirmed"]
    return {
        "reached": reached,
        "levels": levels,
    }


def project_visual(graph: Any, acceptance: Any) -> dict[str, Any] | None:
    """Project one explicitly accepted, current visual without promoting proof."""
    payload = acceptance.payload
    visual_id = _text(
        payload, "visual_id", "source_visual_id", "evidence_id", "artifact_id")
    visual = graph.get(visual_id) if visual_id else None
    if visual is None:
        visual = _linked_node(graph, acceptance, "Evidence") or acceptance
    if _is_superseded(graph, acceptance.id) or _is_superseded(graph, visual.id):
        return None
    visual_payload = visual.payload
    nested = payload.get("visual")
    accepted_visual = nested if isinstance(nested, Mapping) else {}
    mission = _source_mission(graph, acceptance, visual)
    work = _source_work(graph, mission) if mission is not None else None
    title = (
        _text(accepted_visual, "title", "name", "description")
        or _text(visual_payload, "title", "name", "description", "summary")
        or "Accepted visual"
    )
    return {
        "id": visual.id,
        "title": title,
        "description": (
            _text(accepted_visual, "description", "summary")
            or _text(visual_payload, "description", "summary")
            or ""
        ),
        "digest": (
            _text(accepted_visual, "digest", "sha256")
            or _text(visual_payload, "digest", "sha256")
            or visual.digest
        ),
        "accepted_at": (
            _text(payload, "accepted_at") or acceptance.created_at
        ),
        "source_work": {
            "id": work.id if work is not None else None,
            "title": (
                consumer_title(
                    _text(work.payload, "title", "summary", "goal"),
                    fallback="Work",
                    authored=bool(_text(work.payload, "title")),
                )
                if work is not None else None
            ),
        },
        "source_build": {
            "id": mission.id if mission is not None else None,
            "title": (
                consumer_title(
                    _text(mission.payload, "title", "goal", "outcome"),
                    fallback="Build",
                )
                if mission is not None else None
            ),
        },
        "proof": _proof(graph, mission),
    }


def _is_visual_acceptance(graph: Any, node: Any) -> bool:
    marker = node.payload.get("kind") or node.payload.get("effect")
    if marker in _VISUAL_ACCEPTANCE_KINDS:
        return True
    if marker not in _GENERAL_ACCEPTANCE_KINDS:
        return False
    if (
        isinstance(node.payload.get("visual"), Mapping)
        or _text(node.payload, "visual_id", "source_visual_id")
    ):
        return True
    evidence = _linked_node(graph, node, "Evidence")
    return evidence is not None and evidence.payload.get("kind") == "visual"


def _acceptance_markers(graph: Any) -> Iterator[Any]:
    """Every Event or Receipt whose kind (or a Receipt's effect) is an
    acceptance marker, newest first. The native store refuses a page above
    1000 nodes (2026-09-16: the Library returned 500 storage.invalid_page_size
    to the app), so the kind-indexed selector pages through the markers
    instead of one unbounded scan of every Event and Receipt."""
    kinds = sorted(_VISUAL_ACCEPTANCE_KINDS | _GENERAL_ACCEPTANCE_KINDS)
    filters: list[tuple[str, dict[str, Any]]] = [
        ("Event", {"kinds": kinds}), ("Receipt", {"kinds": kinds})]
    filters.extend(("Receipt", {"payload": {"effect": kind}}) for kind in kinds)
    for node_type, selection in filters:
        yield from iter_select(graph, node_type, **selection)


class LibraryProduct:
    """Bounded read-only Library facade over current Memory records."""

    def __init__(self, service: MissionService):
        self.service = service

    @staticmethod
    def parse_limit(value: object = None) -> int:
        return product_core.parse_limit(
            value, error=LibraryProductError, code="library.limit_invalid",
            default=LIBRARY_DEFAULT_LIMIT, maximum=LIBRARY_MAX_LIMIT)

    def list_knowledge(
        self, *, limit: object = None, repo_root: object = None,
    ) -> dict[str, Any]:
        bounded = self.parse_limit(limit)
        repository = str(repo_root or "") or None
        records = self.service.memories(
            repo_root=repository, limit=bounded + 1)
        selected = records[:bounded]
        return {
            "knowledge": [project_knowledge(record) for record in selected],
            "visuals": self.list_visuals(limit=bounded),
            "pagination": {
                "limit": bounded,
                "returned": len(selected),
                "truncated": len(records) > bounded,
            },
        }

    def list_visuals(self, *, limit: object = None) -> list[dict[str, Any]]:
        bounded = self.parse_limit(limit)
        graph = self.service.graph
        candidates = {
            node.id: node
            for node in _acceptance_markers(graph)
            if _is_visual_acceptance(graph, node)
        }.values()
        candidates = sorted(candidates, key=lambda node: node.id, reverse=True)
        visuals = []
        seen = set()
        for acceptance in candidates:
            projected = project_visual(graph, acceptance)
            if projected is None or projected["id"] in seen:
                continue
            seen.add(projected["id"])
            visuals.append(projected)
            if len(visuals) == bounded:
                break
        return visuals
