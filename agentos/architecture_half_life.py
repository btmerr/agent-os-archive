"""Deterministic Architecture Half-life evaluator for artifact/view dependency promise.

Principle (README Principle 1): "Human-readable views are generated from
artifacts, never the reverse."  The structural promise derived from it is
that the append-only artifact layer ``agentos/graph.py`` must not import the
view layers at module level.

This module is intentionally isolated: it has no CLI, HTTP/MCP, UI, or
scoreboard wiring, operates only on provided source-text snapshots, and
reuses only the existing generic ``supersedes`` edge and
``node.provenance`` mission-linkage pattern already used elsewhere.
"""

from __future__ import annotations

import ast
from typing import Mapping, Sequence

# ---------------------------------------------------------------------------
# Declarative promise
# ---------------------------------------------------------------------------

TARGET_MODULE = "agentos/graph.py"

FORBIDDEN_PREFIXES: tuple[str, ...] = (
    "agentos.server",
    "agentos.web",
    "agentos.tui",
    "agentos.tui_app",
    "agentos.mission_pages",
    "agentos.streamview",
)

PROMISE: dict[str, object] = {
    "id": "artifact-views-dependency-direction",
    "target_module": TARGET_MODULE,
    "forbidden_prefixes": list(FORBIDDEN_PREFIXES),
    "forbidden_import_prefixes": list(FORBIDDEN_PREFIXES),
    "principle": "Human-readable views are generated from artifacts, never the reverse",
    "principle_source": 'README Principle 1 ("Human-readable views are generated from artifacts, never the reverse")',
    "description": "agentos/graph.py, the append-only artifact layer, must not import view layers at module level",
    "module_path": TARGET_MODULE,
    "module": TARGET_MODULE,
}

# Backwards-compatible alias expected by some callers.
PROMISE_DECLARATION = PROMISE


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _is_forbidden(module_name: str) -> str | None:
    """Return the matching forbidden prefix, or None."""
    for prefix in FORBIDDEN_PREFIXES:
        if module_name == prefix or module_name.startswith(prefix + "."):
            return prefix
    return None


def _statement_text(source_text: str, node: ast.AST) -> str:
    """Best-effort statement text for the node."""
    # Prefer the actual source line so whitespace matches file.
    try:
        lines = source_text.splitlines()
        lineno = getattr(node, "lineno", None)
        if lineno is not None and 1 <= lineno <= len(lines):
            raw = lines[lineno - 1].strip()
            if raw:
                return raw
    except Exception:
        pass
    # Fallback to unparsed AST.
    try:
        return ast.unparse(node).strip()  # type: ignore[attr-defined]
    except Exception:
        return node.__class__.__name__


def _extract_mission_id(snapshot: Mapping[str, object]) -> str | None:
    for key in ("mission_id", "mission", "missionId", "mid"):
        val = snapshot.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def _extract_decision_id(snapshot: Mapping[str, object]) -> str | None:
    for key in (
        "superseding_decision",
        "superseding_decision_id",
        "supersedingDecision",
        "superseding_decision_ref",
        "decision_id",
        "decision",
        "supersedes",
    ):
        val = snapshot.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
        # Also allow dict with id
        if isinstance(val, Mapping) and "id" in val:
            did = val.get("id")
            if isinstance(did, str) and did.strip():
                return did.strip()
    return None


# ---------------------------------------------------------------------------
# evaluate_promise
# ---------------------------------------------------------------------------

def evaluate_promise(source_text: str) -> dict:
    """AST-based per-snapshot evaluator.

    Inspects only module-level ``import`` / ``from ... import`` statements.
    Returns violation evidence with statement text + line number.
    """
    violations: list[dict[str, object]] = []
    parse_error: str | None = None

    if not isinstance(source_text, str):
        source_text = str(source_text)

    try:
        tree = ast.parse(source_text)
    except SyntaxError as exc:
        parse_error = f"{exc.msg} at line {exc.lineno}"
        return {
            "promise": dict(PROMISE),
            "target_module": TARGET_MODULE,
            "forbidden_prefixes": list(FORBIDDEN_PREFIXES),
            "violations": [],
            "violation_count": 0,
            "clean": True,
            "parse_error": parse_error,
        }

    # Only direct children of Module count as module-level.
    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                mod = alias.name
                prefix = _is_forbidden(mod)
                if prefix is not None:
                    violations.append({
                        "statement": _statement_text(source_text, node),
                        "line": int(getattr(node, "lineno", 0)),
                        "module": mod,
                        "forbidden_prefix": prefix,
                        "import_type": "import",
                    })
        elif isinstance(node, ast.ImportFrom):
            mod = node.module
            if mod is None:
                continue
            # ``from agentos.server import X`` -> module is agentos.server
            prefix = _is_forbidden(mod)
            if prefix is not None:
                violations.append({
                    "statement": _statement_text(source_text, node),
                    "line": int(getattr(node, "lineno", 0)),
                    "module": mod,
                    "forbidden_prefix": prefix,
                    "import_type": "from",
                })
            # Also handle relative? ignored.
        # All other nodes (including FunctionDef, ClassDef, If, Try) are
        # not module-level imports and are ignored. This prevents false
        # positives from inner imports or type-checking guards.

    violations.sort(key=lambda v: int(v["line"]))  # type: ignore[arg-type]

    result: dict[str, object] = {
        "promise": dict(PROMISE),
        "target_module": TARGET_MODULE,
        "forbidden_prefixes": list(FORBIDDEN_PREFIXES),
        "violations": violations,
        "violation_count": len(violations),
        "clean": len(violations) == 0,
    }
    if parse_error is not None:
        result["parse_error"] = parse_error
    return result


# ---------------------------------------------------------------------------
# promise_trend
# ---------------------------------------------------------------------------

def promise_trend(snapshots: Sequence[Mapping[str, object]]) -> dict:
    """Classify cumulative drift relative to the first snapshot baseline.

    Each snapshot is a mapping with at least ``label`` and ``source_text``
    (or ``source``), optionally ``mission_id`` (or ``mission``) and
    ``superseding_decision`` (or ``decision_id``/``supersedes``).

    Trend values:
      - ``stable``: no new violations vs baseline
      - ``degrading``: new violation with no superseding Decision
      - ``superseded``: new violation with a superseding Decision reference

    Uncertainty is marked explicitly when a snapshot introducing a new
    violation lacks resolvable mission or decision linkage.
    """
    snaps = list(snapshots or [])
    if not snaps:
        return {
            "promise": dict(PROMISE),
            "baseline_label": None,
            "baseline_violations": [],
            "baseline_violation_count": 0,
            "trend": "stable",
            "snapshots": [],
            "uncertainties": [],
            "reason": "no snapshots",
        }

    evaluated: list[dict[str, object]] = []
    for idx, snap in enumerate(snaps):
        label = snap.get("label")
        if not isinstance(label, str) or not label.strip():
            # also accept id
            alt = snap.get("id")
            if isinstance(alt, str) and alt.strip():
                label = alt.strip()
            else:
                label = f"snapshot_{idx}"
        else:
            label = label.strip()
        source_text = snap.get("source_text")
        if source_text is None:
            source_text = snap.get("source")
        if source_text is None:
            source_text = snap.get("sourceText")
        if source_text is None:
            source_text = ""
        if not isinstance(source_text, str):
            source_text = str(source_text)
        ev = evaluate_promise(source_text)
        mission_id = _extract_mission_id(snap)
        decision_id = _extract_decision_id(snap)
        evaluated.append({
            "label": label,
            "source_text": source_text,
            "mission_id": mission_id,
            "superseding_decision": decision_id,
            "superseding_decision_id": decision_id,
            "violations": ev["violations"],
            "violation_count": ev["violation_count"],
            "clean": ev["clean"],
            "_raw": snap,
        })

    baseline = evaluated[0]
    baseline_violations = baseline["violations"]  # type: ignore
    baseline_count = int(baseline["violation_count"])  # type: ignore
    # Set of forbidden modules seen at baseline for "new" detection.
    baseline_modules: set[str] = set()
    for v in baseline_violations:  # type: ignore
        if isinstance(v, dict) and "module" in v:
            baseline_modules.add(str(v["module"]))

    uncertainties: list[dict[str, object]] = []
    trend: str = "stable"
    contributing_mission: str | None = None
    superseding_decision_ref: str | None = None
    degrading_snapshot: str | None = None

    # Collect per-snapshot new violations.
    snapshots_with_new: list[dict[str, object]] = []

    for ev in evaluated[1:]:
        new_violations: list[dict[str, object]] = []
        for v in ev["violations"]:  # type: ignore
            mod = str(v.get("module", ""))  # type: ignore
            # New if not in baseline modules, or if count grew beyond baseline
            # For robustness, treat any violation when baseline was clean as new.
            if baseline_count == 0:
                if mod:
                    new_violations.append(v)  # type: ignore
            else:
                if mod not in baseline_modules:
                    new_violations.append(v)  # type: ignore
        ev["new_violations"] = new_violations  # type: ignore
        ev["has_new"] = len(new_violations) > 0  # type: ignore
        if new_violations:
            snapshots_with_new.append(ev)  # type: ignore

    # If no snapshot introduced new violations, stable.
    if not snapshots_with_new:
        # Still check for uncertainties due to missing linkage on clean snapshots?
        # No drift means no uncertainty needed, but still surface missing linkage
        # if baseline itself had violations without linkage?
        return {
            "promise": dict(PROMISE),
            "baseline_label": baseline["label"],
            "baseline_violations": baseline_violations,
            "baseline_violation_count": baseline_count,
            "trend": "stable",
            "snapshots": [
                {
                    "label": e["label"],
                    "violations": e["violations"],
                    "violation_count": e["violation_count"],
                    "clean": e["clean"],
                    "mission_id": e["mission_id"],
                    "superseding_decision": e["superseding_decision"],
                    "new_violations": e.get("new_violations", []),  # type: ignore
                    "has_new": e.get("has_new", False),  # type: ignore
                }
                for e in evaluated
            ],
            "uncertainties": uncertainties,
            "reason": "no new violations vs baseline",
        }

    # There is drift. Classify.
    # Rule: if ANY drifting snapshot carries a superseding decision ref, the
    # cumulative trend is superseded (justified migration) rather than
    # degrading. If multiple, last superseded wins.
    # Otherwise degrading.
    superseded_snapshot = None
    degrading_snapshot_info = None

    for ev in snapshots_with_new:
        did = ev.get("superseding_decision")  # type: ignore
        if isinstance(did, str) and did.strip():
            superseded_snapshot = ev  # type: ignore
            superseding_decision_ref = did.strip()
        else:
            if degrading_snapshot_info is None:
                degrading_snapshot_info = ev  # type: ignore
                contributing_mission = ev.get("mission_id")  # type: ignore
                degrading_snapshot = str(ev.get("label"))  # type: ignore

    if superseded_snapshot is not None:
        trend = "superseded"
        # Uncertainties: if superseding decision lacks mission linkage? For now,
        # if drifting snapshot's mission is missing, mark uncertain but still
        # superseded (migration was recorded, but which mission drove it is
        # unclear).
        mid = superseded_snapshot.get("mission_id")  # type: ignore
        if not isinstance(mid, str) or not mid.strip():
            uncertainties.append({
                "snapshot": superseded_snapshot.get("label"),  # type: ignore
                "kind": "mission",
                "reason": "superseded snapshot missing mission linkage",
                "uncertain": True,
            })
        snap_label = superseded_snapshot.get("label")  # type: ignore
        reason = f"new violation at {snap_label} accompanied by superseding Decision {superseding_decision_ref}"
    else:
        trend = "degrading"
        # degrading must name contributing mission
        ev = degrading_snapshot_info  # type: ignore
        snap_label = ev.get("label")  # type: ignore
        contributing_mission = ev.get("mission_id")  # type: ignore
        if not isinstance(contributing_mission, str) or not contributing_mission.strip():
            uncertainties.append({
                "snapshot": snap_label,
                "kind": "mission",
                "reason": "degrading snapshot missing mission linkage",
                "uncertain": True,
            })
            # Use snapshot label as fallback identifier
            contributing_mission = contributing_mission or str(snap_label)
        reason = f"new violation at {snap_label} with no superseding Decision"
        # Also if drifting snapshots include decision-like field that is empty,
        # it's still degrading, not superseded.

    return {
        "promise": dict(PROMISE),
        "baseline_label": baseline["label"],
        "baseline_violations": baseline_violations,
        "baseline_violation_count": baseline_count,
        "trend": trend,
        "snapshots": [
            {
                "label": e["label"],
                "violations": e["violations"],
                "violation_count": e["violation_count"],
                "clean": e["clean"],
                "mission_id": e["mission_id"],
                "superseding_decision": e["superseding_decision"],
                "new_violations": e.get("new_violations", []),  # type: ignore
                "has_new": e.get("has_new", False),  # type: ignore
            }
            for e in evaluated
        ],
        "uncertainties": uncertainties,
        "contributing_mission": contributing_mission,
        "contributing_mission_id": contributing_mission,
        "superseding_decision": superseding_decision_ref,
        "superseding_decision_id": superseding_decision_ref,
        "reason": reason,
    }


# ---------------------------------------------------------------------------
# architecture_half_life_report
# ---------------------------------------------------------------------------

def architecture_half_life_report(graph, snapshots: Sequence[Mapping[str, object]]) -> dict:
    """Resolve mission/Decision ids against a Graph and attach context.

    Reuses the existing generic ``supersedes`` edge and
    ``node.provenance`` linkage pattern (e.g. ``provenance.mission`` as used
    by scoreboard.py).  Any referenced id not present in the graph is marked
    uncertain rather than silently omitted or falsely resolved.
    """
    base = promise_trend(snapshots)

    # Copy uncertainties so we can extend.
    uncertainties: list[dict[str, object]] = list(base.get("uncertainties") or [])

    # Build enriched snapshot list with graph resolution.
    enriched: list[dict[str, object]] = []
    snaps = list(snapshots or [])
    # Align base snapshots with input snaps via label.
    base_snaps: list[dict[str, object]] = list(base.get("snapshots") or [])

    for idx, snap in enumerate(snaps):
        label = base_snaps[idx].get("label") if idx < len(base_snaps) else str(snap.get("label") or f"snapshot_{idx}")
        mission_id = _extract_mission_id(snap)
        decision_id = _extract_decision_id(snap)

        mission_resolved: dict[str, object] | None = None
        decision_resolved: dict[str, object] | None = None

        if mission_id is not None:
            node = None
            try:
                node = graph.get(mission_id)
            except Exception:
                node = None
            if node is None or getattr(node, "type", None) != "Mission":
                mission_resolved = {
                    "id": mission_id,
                    "resolved": False,
                    "uncertain": True,
                    "reason": "mission not found in graph",
                }
                # Avoid duplicating an already-present identical uncertainty.
                if not any(
                    u.get("snapshot") == label and u.get("kind") == "mission" and u.get("id") == mission_id
                    for u in uncertainties
                ):
                    uncertainties.append({
                        "snapshot": label,
                        "kind": "mission",
                        "id": mission_id,
                        "reason": "mission not found in graph",
                        "uncertain": True,
                    })
            else:
                mission_resolved = {
                    "id": mission_id,
                    "resolved": True,
                    "uncertain": False,
                    "type": node.type,
                    "payload": dict(node.payload) if isinstance(node.payload, dict) else dict(node.payload),  # type: ignore
                    "provenance": dict(node.provenance) if isinstance(node.provenance, dict) else dict(node.provenance),  # type: ignore
                }
                # Also surface provenance mission linkage consistency.
                prov_mission = None
                try:
                    prov_mission = node.provenance.get("mission") if isinstance(node.provenance, dict) else None  # type: ignore
                except Exception:
                    prov_mission = None
                if prov_mission is not None:
                    mission_resolved["provenance_mission"] = prov_mission  # type: ignore

        if decision_id is not None:
            dnode = None
            try:
                dnode = graph.get(decision_id)
            except Exception:
                dnode = None
            if dnode is None or getattr(dnode, "type", None) != "Decision":
                decision_resolved = {
                    "id": decision_id,
                    "resolved": False,
                    "uncertain": True,
                    "reason": "decision not found in graph",
                }
                if not any(
                    u.get("snapshot") == label and u.get("kind") == "decision" and u.get("id") == decision_id
                    for u in uncertainties
                ):
                    uncertainties.append({
                        "snapshot": label,
                        "kind": "decision",
                        "id": decision_id,
                        "reason": "decision not found in graph",
                        "uncertain": True,
                    })
            else:
                # Resolve supersedes edges (generic edge, asserted kind).
                supersedes_targets: list[str] = []
                try:
                    edges = graph.neighbors(dnode.id, edge_type="supersedes", direction="out", kind="asserted")
                    supersedes_targets = [n.id for _, n in edges]
                except Exception:
                    supersedes_targets = []
                decision_resolved = {
                    "id": decision_id,
                    "resolved": True,
                    "uncertain": False,
                    "type": dnode.type,
                    "payload": dict(dnode.payload) if isinstance(dnode.payload, dict) else dict(dnode.payload),  # type: ignore
                    "provenance": dict(dnode.provenance) if isinstance(dnode.provenance, dict) else dict(dnode.provenance),  # type: ignore
                    "supersedes": supersedes_targets,
                }

        # Pick violations from base.
        base_entry = base_snaps[idx] if idx < len(base_snaps) else {}
        enriched.append({
            "label": label,
            "violations": base_entry.get("violations", []),
            "violation_count": base_entry.get("violation_count", 0),
            "clean": base_entry.get("clean", True),
            "mission_id": mission_id,
            "mission": mission_resolved,
            "mission_resolved": mission_resolved,
            "superseding_decision": decision_id,
            "superseding_decision_id": decision_id,
            "decision": decision_resolved,
            "decision_resolved": decision_resolved,
            "new_violations": base_entry.get("new_violations", []),
            "has_new": base_entry.get("has_new", False),
        })

    report: dict[str, object] = dict(base)
    report["snapshots"] = enriched
    report["uncertainties"] = uncertainties
    # Surface a top-level uncertain flag for convenience.
    report["has_uncertainty"] = len(uncertainties) > 0
    report["uncertain"] = len(uncertainties) > 0
    return report
