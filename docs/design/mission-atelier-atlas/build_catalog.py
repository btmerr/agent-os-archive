"""Build and validate the repository-owned Agent OS UI Atlas.

The one-artifact-per-file JSON under ``src/`` is canonical. This standard-
library builder deterministically produces the compact catalog manifest and
the dependency-free browser runtime. Use ``--check`` in review and CI to fail
on source, manifest, or generated-output drift without writing files.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path


ROOT = Path(__file__).resolve().parent
SRC = ROOT / "src"
# Current authority page names read from
# figma-port-manifest.json's source_of_truth.current_authority_pages. These
# are distinct from same-named legacy top-level source_of_truth fields (e.g.
# component_contact_sheet, product_map_page); the builder never substitutes
# a legacy ID when a current field is absent.
CURRENT_AUTHORITY_PAGE_KEYS = (
    "official_direction",
    "visual_references",
    "foundations",
    "components",
    "work",
    "canvas",
    "builds",
    "library_and_settings",
    "visual_history_and_provenance",
    "change_log",
)
BANDS = [
    {"id": "foundations", "name": "Foundations", "description": "Neutral studio tokens and semantic state roles.", "columns": 1, "width": 390, "height": 286},
    {"id": "controls", "name": "Controls & chrome", "description": "Tactile controls that stay quiet until useful.", "columns": 4, "width": 336, "height": 238},
    {"id": "orientation", "name": "Legacy run orientation", "description": "Historical identity, location, state, and selected-run components.", "columns": 4, "width": 336, "height": 238},
    {"id": "mission", "name": "Legacy run evidence", "description": "Historical evidence, scope, provenance, activity, and receipt components.", "columns": 4, "width": 336, "height": 238},
    {"id": "decisions", "name": "Decision surfaces", "description": "Consequential actions beside boundary and recovery meaning.", "columns": 3, "width": 440, "height": 244},
    {"id": "visual-memory", "name": "Visual history & provenance", "description": "Recognizable Versions, truthful comparison, causal attribution, protected qualities, and append-only recovery.", "columns": 3, "width": 440, "height": 270},
    {"id": "schema", "name": "Schema-safe neutrality", "description": "Settled records never imply proof the schema cannot provide.", "columns": 3, "width": 440, "height": 238},
    {"id": "states", "name": "System states", "description": "Loading, absence, connection, lookup, and permission states.", "columns": 3, "width": 440, "height": 230},
    {"id": "views", "name": "Product references & proofs", "description": "Current Work / Canvas / Builds authority followed by historical cross-platform proofs.", "columns": 3, "width": 440, "height": 310},
    {"id": "visual-memory-flows", "name": "Visual recovery flows", "description": "Known-good recovery, attribution, protected drift, candidate selection, and degraded replay.", "columns": 1, "width": 1476, "height": 230},
    {"id": "flows", "name": "Legacy lifecycle & recovery", "description": "Historical runtime paths, recovery branches, and checkpoints.", "columns": 1, "width": 1476, "height": 230},
]
REQUIRED_FIELDS = ("id", "kind", "name", "band", "description")
COUNT_KEYS = {
    "artifact_count": lambda items: len(items),
    "foundation_count": lambda items: sum(item["kind"] == "foundation" for item in items),
    "component_family_count": lambda items: sum(item["kind"] == "component" for item in items),
    "system_state_count": lambda items: sum(item["kind"] == "system" for item in items),
    "view_count": lambda items: sum(item["kind"] == "view" for item in items),
    "flow_count": lambda items: sum(item["kind"] == "flow" for item in items),
}


def read_json(path: Path) -> dict:
    with path.open(encoding="utf-8") as handle:
        value = json.load(handle)
    if not isinstance(value, dict) or not value:
        raise ValueError(f"Atlas source must be a non-empty object: {path}")
    return value


def _require(mapping: dict, key: str, context: str):
    if not isinstance(mapping, dict) or key not in mapping or mapping[key] in (None, "", {}):
        raise ValueError(
            f"figma-port-manifest.json missing required field: {context}"
        )
    return mapping[key]


def load_manifest_metadata(figma_port: dict) -> dict:
    """Validate and extract the shared Figma/publication metadata this
    builder depends on from figma-port-manifest.json. Every field is read
    by name and required; none falls back to a default or a similarly
    named legacy field."""
    version = _require(figma_port, "version", "version")
    generated_at = _require(figma_port, "generated_at", "generated_at")

    source_of_truth = _require(figma_port, "source_of_truth", "source_of_truth")
    file_key = _require(source_of_truth, "file_key", "source_of_truth.file_key")
    file_url = _require(source_of_truth, "file_url", "source_of_truth.file_url")
    product_map_page = _require(
        source_of_truth, "product_map_page", "source_of_truth.product_map_page"
    )
    current_authority_pages = _require(
        source_of_truth,
        "current_authority_pages",
        "source_of_truth.current_authority_pages",
    )

    pages = {
        key: _require(
            current_authority_pages,
            key,
            f"source_of_truth.current_authority_pages.{key}",
        )
        for key in CURRENT_AUTHORITY_PAGE_KEYS
    }
    counts: dict[str, int] = {}
    for page_id in pages.values():
        counts[page_id] = counts.get(page_id, 0) + 1
    duplicate_ids = {page_id for page_id, count in counts.items() if count > 1}
    if duplicate_ids:
        collisions = sorted(
            f"{name}={page_id}"
            for name, page_id in pages.items()
            if page_id in duplicate_ids
        )
        raise ValueError(
            "Duplicate current_authority_pages identity assigned to "
            "multiple page names: " + ", ".join(collisions)
        )

    current_publication = _require(
        figma_port, "current_publication", "current_publication"
    )
    publication_status = _require(
        current_publication, "status", "current_publication.status"
    )

    linked_proofs = _require(figma_port, "linked_proofs", "linked_proofs")
    if not isinstance(linked_proofs, list) or not linked_proofs:
        raise ValueError(
            "figma-port-manifest.json missing required field: linked_proofs"
        )
    foreign_proof_url = _require(
        linked_proofs[0], "figma_file_url", "linked_proofs[0].figma_file_url"
    )

    return {
        "version": version,
        "generated_at": generated_at,
        "file_key": file_key,
        "file_url": file_url,
        "product_map_page": product_map_page,
        "pages": pages,
        "publication_status": publication_status,
        "foreign_proof_url": foreign_proof_url,
    }


def source_payloads(folder: str) -> list[dict]:
    payloads: list[dict] = []
    for path in sorted((SRC / folder).glob("*.json")):
        payload = read_json(path)
        payload.setdefault("source", str(path.relative_to(ROOT)))
        payloads.append(payload)
    return sorted(payloads, key=lambda item: (item.get("order", 0), item["source"]))


def node_url(file_url: str, node: str | None) -> str:
    if not node:
        return file_url
    return f"{file_url}?node-id={str(node).replace(':', '-')}"


def normalize_item(raw: dict, product_figma_url: str) -> dict:
    item = dict(raw)
    item.pop("order", None)
    node = item.pop("figma_node", None)
    figma_file_url = item.pop("figma_file_url", product_figma_url)
    item["figmaNode"] = node
    item["figmaUrl"] = node_url(figma_file_url, node)

    extra_nodes = item.pop("figma_nodes", [])
    if extra_nodes:
        item["figmaNodes"] = [
            {
                "label": entry["label"],
                "node": entry["node"],
                "url": node_url(figma_file_url, entry["node"]),
            }
            for entry in extra_nodes
        ]

    key_map = {
        "brain_boundary": "brainBoundary",
        "implementation_path": "implementationPath",
        "live_proof_url": "liveProofUrl",
        "runtime_status": "runtimeStatus",
    }
    for source_key, runtime_key in key_map.items():
        if source_key in item:
            item[runtime_key] = item.pop(source_key)

    mission_id = item.pop("mission_id", None)
    mission_title = item.pop("mission_title", None)
    mission_state = item.pop("mission_state", None)
    if mission_id:
        state = item.get("states", ["neutral"])[0]
        default_state = {
            "ready": "SPEC_READY snapshot",
            "running": "RUNNING",
            "recovery": "RECOVERY_REQUIRED",
            "settled": "Settled schema-only",
        }.get(state, str(state).upper())
        item["mission"] = {
            "id": mission_id,
            "title": mission_title or item["name"],
            "state": mission_state or default_state,
        }

    item.setdefault("variants", ["Canonical"])
    item.setdefault("surfaces", ["shared"])
    item.setdefault("states", ["neutral"])
    item.setdefault("related", [])
    if item["kind"] == "view":
        platform = next(
            (name for name in ("compact", "iphone", "ipad", "mac", "push") if name in item["id"]),
            "wide",
        )
        item.setdefault("preview", {"type": "view", "platform": platform, "mode": item["variants"][0]})
    elif item["kind"] == "flow":
        item.setdefault("preview", {"type": "flow"})
    elif item["kind"] == "system":
        item.setdefault("preview", {"type": "system", "state": item["states"][0], "message": item["description"]})
    elif item["kind"] == "foundation":
        item.setdefault("preview", {"type": "foundation"})
    else:
        item.setdefault("preview", {})
    return item


def build(figma_port: dict | None = None) -> tuple[str, str]:
    if figma_port is None:
        figma_port = read_json(ROOT / "figma-port-manifest.json")
    metadata = load_manifest_metadata(figma_port)

    foundations = source_payloads("foundations")
    components = source_payloads("components")
    views = source_payloads("views")
    flows = source_payloads("flows")

    system_items: list[dict] = []
    for component_item in components:
        for system_item in component_item.pop("system_items", []):
            system_item = dict(system_item)
            system_item.setdefault("source", component_item["source"])
            system_item.setdefault("related", [component_item["id"]])
            system_items.append(system_item)

    raw_items = foundations + components + system_items + views + flows
    for raw in raw_items:
        missing = [field for field in REQUIRED_FIELDS if not raw.get(field)]
        if missing:
            raise ValueError(f"{raw.get('source', '<inline>')} missing required fields: " + ", ".join(missing))

    items = [normalize_item(raw, metadata["file_url"]) for raw in raw_items]
    item_ids = [item["id"] for item in items]
    duplicates = sorted({item_id for item_id in item_ids if item_ids.count(item_id) > 1})
    if duplicates:
        raise ValueError("Duplicate Atlas IDs: " + ", ".join(duplicates))

    band_ids = {band["id"] for band in BANDS}
    unknown_bands = sorted({item["band"] for item in items if item["band"] not in band_ids})
    if unknown_bands:
        raise ValueError("Unknown Atlas bands: " + ", ".join(unknown_bands))

    id_set = set(item_ids)
    unresolved = sorted(
        {
            f"{item['id']} -> {related}"
            for item in items
            for related in item["related"]
            if related not in id_set
        }
    )
    if unresolved:
        raise ValueError("Unresolved Atlas relationships: " + ", ".join(unresolved))

    edge_pairs = {
        (item["id"], related)
        for item in items
        for related in item["related"]
        if related != item["id"]
    }
    edges = [{"from": source, "to": target} for source, target in sorted(edge_pairs)]

    expected_counts = {key: counter(items) for key, counter in COUNT_KEYS.items()}
    manifest_counts = figma_port.get("browser_atlas", {})
    drift = {
        key: (manifest_counts.get(key), expected)
        for key, expected in expected_counts.items()
        if manifest_counts.get(key) != expected
    }
    if drift:
        detail = ", ".join(
            f"{key}={actual!r} expected {expected}"
            for key, (actual, expected) in drift.items()
        )
        raise ValueError("figma-port-manifest inventory drift: " + detail)

    compiled = {
        "meta": {
            "title": "Agent OS · UI Atlas",
            "subtitle": "Work / Canvas / Builds authority · visual history, components, responsive references, and historical proof",
            "version": metadata["version"],
            "generatedAt": metadata["generated_at"],
            "figmaFileKey": metadata["file_key"],
            "figmaFileUrl": metadata["file_url"],
            "referencePack": "web/app/general-product/primary-workflow",
        },
        "tokens": foundations[0].get("tokens", {}),
        "bands": BANDS,
        "items": items,
        "edges": edges,
        "figmaPort": figma_port,
    }
    pages = metadata["pages"]
    catalog = {
        "id": "agent-os-ui-atlas",
        "version": metadata["version"],
        "generated_at": metadata["generated_at"],
        "product_page": "Work",
        "visual_direction": "Work / Canvas / Builds product authority with historical operational inventory",
        "figma": {
            "current_file_key": metadata["file_key"],
            "current_file_url": metadata["file_url"],
            "publication_status": metadata["publication_status"],
            "official_direction_page": pages["official_direction"],
            "visual_references_page": pages["visual_references"],
            "foundations_page": pages["foundations"],
            "components_page": pages["components"],
            "work_page": pages["work"],
            "canvas_page": pages["canvas"],
            "builds_page": pages["builds"],
            "library_and_settings_page": pages["library_and_settings"],
            "visual_history_and_provenance_page": pages["visual_history_and_provenance"],
            "change_log_page": pages["change_log"],
            "component_contact_sheet_node": pages["components"],
            "product_map_node": metadata["product_map_page"],
            "foreign_proof_file_url": metadata["foreign_proof_url"],
        },
        "reference_pack": "web/app/general-product/primary-workflow",
        "inventory": expected_counts,
        "source_globs": [
            "src/foundations/*.json",
            "src/components/*.json",
            "src/views/*.json",
            "src/flows/*.json",
        ],
        "runtime_catalog": "atlas-data.generated.js",
        "figma_port_manifest": "figma-port-manifest.json",
        "entry_point": "index.html",
        "notes": [
            "The repository-owned source is canonical; session visualizations are derived.",
            "Every artifact has a keyboard-friendly outline and direct authority links.",
            "Live proof remains absent until a verified runtime URL is recorded.",
        ],
    }
    catalog_text = json.dumps(catalog, indent=2, ensure_ascii=False) + "\n"
    runtime_text = (
        "/* Generated by build_catalog.py; edit src JSON, not this file. */\n"
        "window.AGENT_OS_ATLAS = "
        + json.dumps(compiled, separators=(",", ":"), ensure_ascii=False)
        + ";\n"
    )
    return catalog_text, runtime_text


def check_output(path: Path, expected: str) -> bool:
    try:
        actual = path.read_text(encoding="utf-8")
    except OSError:
        return False
    return actual == expected


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="validate sources and fail if generated outputs are stale")
    args = parser.parse_args()
    catalog_text, runtime_text = build()
    outputs = {
        ROOT / "catalog.json": catalog_text,
        ROOT / "atlas-data.generated.js": runtime_text,
    }
    if args.check:
        stale = [
            str(path.relative_to(ROOT))
            for path, text in outputs.items()
            if not check_output(path, text)
        ]
        if stale:
            print("Atlas generated output is stale: " + ", ".join(stale))
            return 1
        print("Atlas sources, manifest, relationships, and generated output are valid.")
        return 0
    for path, text in outputs.items():
        path.write_text(text, encoding="utf-8")
    print("Built UI Atlas: " + ", ".join(str(path.relative_to(ROOT)) for path in outputs))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
