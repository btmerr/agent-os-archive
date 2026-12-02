"""Deterministic, read-only reconstruction of a recorded mission.

The zero-write guarantee is scoped to replaying a settled state root with no
open writer. An active writer's WAL does not provide a stable replay boundary
and is deliberately outside that guarantee.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

from . import __version__
from .bundles import collect_mission_bundle, project_mission_settlement
from .evidence import _chain_from_integrity
from .graph import Graph, Node
from .ids import content_digest
from .outcome import outcome_receipt
from .projections import MissionSettlementProjection

FORMAT = "agentos-mission-replay"
FORMAT_VERSION = 1


def replay_mission(
    graph: Graph, mission_id: str, *, mission_state: str | None = None,
    mission_snapshot: tuple[str | None, str | None] | None = None,
    settlement_projection: MissionSettlementProjection | None = None,
) -> dict:
    """Project one mission and its retained artifacts without changing state."""
    bundle = collect_mission_bundle(graph, mission_id)
    if bundle.mission.type != "Mission":
        from .graph import GraphError
        raise GraphError("graph.node_not_found", mission_id)

    nodes: dict[str, Node] = {}

    def include(node: Node | None) -> None:
        if node is not None:
            nodes[node.id] = node

    include(bundle.idea)
    include(bundle.conversation)
    include(bundle.mission)
    for event in bundle.events:
        include(event)
    for decision, answers in bundle.decisions:
        include(decision)
        for answer in answers:
            include(answer)
    for run_bundle in bundle.runs:
        include(run_bundle.run)
        for group in (run_bundle.events, run_bundle.evidence,
                      run_bundle.reviews, run_bundle.pull_requests):
            for node in group:
                include(node)
    for receipt in bundle.receipts:
        include(receipt)
    # Include provenance revisions that lead to the selected mission.
    for step in graph.lineage(bundle.mission.id):
        include(step["node"])

    ordered = sorted(nodes.values(), key=lambda node: (node.created_at, node.id))
    chain_rows = {row["id"]: row for row in graph.chain_info(
        [node.id for node in ordered])}
    timeline = []
    for node in ordered:
        integrity = dict(chain_rows.get(node.id, {}))
        integrity["content_digest_matches"] = graph.verify(node.id)
        timeline.append({
            "id": node.id,
            "type": node.type,
            "schema_version": node.schema_version,
            "created_at": node.created_at,
            "digest": node.digest,
            "payload": dict(node.payload),
            "provenance": dict(node.provenance),
            "integrity": integrity,
        })

    runs = []
    for run_bundle in bundle.runs:
        payload = run_bundle.run.payload
        allocation = payload.get("allocation")
        allocation = dict(allocation) if isinstance(allocation, dict) else {}
        run_dir = payload.get("run_dir")
        runs.append({
            "run_id": run_bundle.run.id,
            "execution_context": {
                "repository_root": allocation.get("repository_root"),
                "base_commit": allocation.get("base_commit"),
                "branch_name": allocation.get("branch_name"),
                "worktree_path": allocation.get("worktree_path"),
                "run_directory": run_dir,
            },
            "retained_artifacts": _retained_artifacts(
                run_dir, (graph.state_root if hasattr(graph, 'state_root') else graph.db_path.parent) / "runs"),
        })

    canonical_state, current_run_id, settlement = project_mission_settlement(
        graph, bundle, mission_state=mission_state,
        mission_snapshot=mission_snapshot,
        projection=settlement_projection,
    )
    replay = {
        "format": FORMAT,
        "format_version": FORMAT_VERSION,
        "harness_version": __version__,
        "mission_id": bundle.mission.id,
        # Compatibility alias: mission_state has always meant reducer state.
        "mission_state": canonical_state,
        "canonical_state": canonical_state,
        "displayed_state": settlement.displayed_state,
        "settlement": {
            "merged": settlement.merged,
            "superseded_by": settlement.superseded_by,
            "run_id": current_run_id,
        },
        "outcome_receipt": outcome_receipt(
            graph, bundle, mission_snapshot=(canonical_state, current_run_id),
            settlement_projection=settlement_projection),
        "timeline": timeline,
        "runs": runs,
        "integrity": {
            "nodes": [entry["integrity"] for entry in timeline],
            "graph_chain": _chain_from_integrity(graph.verify_integrity()),
            "included_node_count": len(timeline),
        },
    }
    replay["replay_digest"] = content_digest(replay)
    return replay


def _retained_artifacts(run_dir: object, runs_root: Path) -> list[dict]:
    if not isinstance(run_dir, str):
        return []
    root = Path(run_dir)
    try:
        resolved_root = root.resolve(strict=True)
        resolved_runs = runs_root.resolve(strict=True)
    except OSError:
        return []
    if (not resolved_root.is_dir() or resolved_root == resolved_runs
            or resolved_runs not in resolved_root.parents):
        return []
    artifacts = []
    for path in sorted(root.rglob("*"), key=lambda item: item.as_posix()):
        if path.is_symlink() or not path.is_file():
            continue
        try:
            digest = hashlib.sha256()
            with path.open("rb") as handle:
                for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                    digest.update(chunk)
            artifacts.append({
                "path": path.relative_to(root).as_posix(),
                "size": path.stat().st_size,
                "sha256": digest.hexdigest(),
            })
        except OSError:
            # Supervisors intentionally remove some artifacts at run end.
            continue
    return artifacts
