"""Prior-art memory: deterministic, query-time similarity over past missions.

Read-only over the graph + the missions operational projection. Consumes
derived co-occurrence edges as a signal but writes nothing — no edges, no
nodes. Derived edges are never authority and this module never influences
approval traversals; its output is a decision-time snapshot rendered as
"memory", not a recommendation.

The result is embedded in Decision evidence packs, so entries are hard-capped
and rounded to keep the immutable payload small and its digest deterministic.
"""

from __future__ import annotations

import re

from .cooccurrence import METHOD as COOCCURRENCE_METHOD
from .cooccurrence import path_module_tokens_from_text
from .graph import Graph, Node
from .usage import mission_usage, parse_timestamp

METHOD = "text_similarity"  # reserved for a future derived-edge cache
_MISSION_LIMIT = 500
_MAX_RESULTS = 3
_MIN_SCORE = 0.15
_NEAR_DUPLICATE = 0.6
_GOAL_CHARS = 120
_BLOCKER_LIMIT = 3
_BLOCKER_CHARS = 200

_WORD_RE = re.compile(r"[a-z0-9]{3,}")
_STOPWORDS = frozenset({
    "the", "and", "for", "that", "this", "with", "from", "into", "onto",
    "are", "was", "were", "will", "would", "should", "could", "can", "not",
    "all", "any", "its", "our", "your", "their", "has", "have", "had",
    "when", "then", "than", "them", "they", "there", "here", "where",
    "add", "fix", "make", "use", "new", "now", "one", "two", "per", "via",
    "you", "get", "set", "run", "runs", "test", "tests",
})

_ACTIVE_STATES = frozenset({
    "DRAFT", "PLANNING", "SPEC_READY", "APPROVED", "RUNNING",
    "VERIFYING", "REVIEWING", "WAITING",
})


def text_tokens(text: str) -> set[str]:
    """Word tokens (minus stopwords) plus path/module tokens."""
    if not isinstance(text, str) or not text:
        return set()
    lower = text.lower()
    tokens = {word for word in _WORD_RE.findall(lower)
              if word not in _STOPWORDS}
    tokens |= path_module_tokens_from_text(lower)
    return tokens


def jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    intersection = len(a & b)
    if not intersection:
        return 0.0
    return intersection / len(a | b)


def prior_art(
    graph: Graph, *, text: str, repo_root: str | None = None,
    exclude_ids: frozenset[str] = frozenset(), limit: int = _MAX_RESULTS,
    min_score: float = _MIN_SCORE,
) -> list[dict]:
    """Rank past Missions similar to the given text. Never raises."""
    try:
        return _prior_art(graph, text=text, repo_root=repo_root,
                          exclude_ids=exclude_ids, limit=limit,
                          min_score=min_score)
    except Exception:
        return []


def summarize(entries: list[dict]) -> str:
    """One human line about the memory hit, empty when there is none."""
    if not entries:
        return ""
    top = entries[0]
    if top.get("near_duplicate"):
        return f"near-duplicate of a past mission: {top.get('goal', '')}"
    merged_entries = [e for e in entries if e.get("outcome") == "MERGED"]
    failed_entries = [e for e in entries if e.get("outcome") == "FAILED"]
    if merged_entries:
        duration = merged_entries[0].get("duration_minutes")
        suffix = f" in {duration}m" if isinstance(duration, int) else ""
        return f"a similar mission merged{suffix}"
    if failed_entries:
        blockers = failed_entries[0].get("blockers") or []
        reason = f" ({blockers[0]})" if blockers else ""
        count = len(failed_entries)
        plural = "s" if count > 1 else ""
        return f"{count} similar mission{plural} failed{reason}"
    count = len(entries)
    plural = "s" if count > 1 else ""
    return f"{count} similar past mission{plural} found"


def _prior_art(
    graph: Graph, *, text: str, repo_root: str | None,
    exclude_ids: frozenset[str], limit: int, min_score: float,
) -> list[dict]:
    query_tokens = text_tokens(text)
    if not query_tokens:
        return []
    normalized_root = _normalize_root(repo_root)

    candidates: dict[str, tuple[Node, float, set[str]]] = {}
    missions: dict[str, Node] = {}
    for mission in graph.nodes_of_type("Mission", limit=_MISSION_LIMIT):
        if mission.id in exclude_ids:
            continue
        # superseded revisions are old versions of a mission that is already
        # represented by its head — skip them so memory never repeats itself
        if graph.neighbors(mission.id, edge_type="supersedes", direction="in"):
            continue
        missions[mission.id] = mission
        payload = mission.payload if isinstance(mission.payload, dict) else {}
        mission_text = " ".join(
            str(payload.get(key) or "") for key in ("goal", "outcome"))
        score = jaccard(query_tokens, text_tokens(mission_text))
        if score >= _threshold(mission, normalized_root, min_score):
            candidates[mission.id] = (mission, score, {"text"})

    # co-occurrence: a mission strongly co-occurring with a text match is
    # memory too, discounted by both link strengths
    for matched_id, (matched, matched_score, _) in list(candidates.items()):
        for edge, node in graph.neighbors(
            matched_id, edge_type="derived_from", direction="both",
            kind="derived",
        ):
            if (edge.method != COOCCURRENCE_METHOD or node.type != "Mission"
                    or node.id in exclude_ids or node.id == matched_id):
                continue
            if graph.neighbors(node.id, edge_type="supersedes", direction="in"):
                continue
            weight = edge.weight if isinstance(edge.weight, float) else 0.0
            propagated = matched_score * weight
            existing = candidates.get(node.id)
            if existing is None:
                if propagated >= _threshold(node, normalized_root, min_score):
                    candidates[node.id] = (node, propagated, {"cooccurrence"})
            else:
                signals = existing[2] | {"cooccurrence"}
                candidates[node.id] = (
                    existing[0], max(existing[1], propagated), signals)

    ranked = sorted(
        candidates.values(),
        key=lambda item: (-round(item[1], 3), item[0].id),
    )[:limit]

    return [_entry(graph, mission, score, signals)
            for mission, score, signals in ranked]


def _threshold(mission: Node, normalized_root: str | None,
               min_score: float) -> float:
    """Cross-repo matches must clear a higher bar — shared filenames in an
    unrelated repo should not fabricate memory."""
    if normalized_root is None:
        return min_score
    payload = mission.payload if isinstance(mission.payload, dict) else {}
    repo = payload.get("repository") or {}
    root = _normalize_root(repo.get("root") if isinstance(repo, dict) else None)
    return min_score if root == normalized_root else min_score * 2


def _normalize_root(root: object) -> str | None:
    if not isinstance(root, str) or not root.strip():
        return None
    return root.strip().rstrip("/").lower().replace("\\", "/")


def _entry(graph: Graph, mission: Node, score: float,
           signals: set[str]) -> dict:
    payload = mission.payload if isinstance(mission.payload, dict) else {}
    outcome = _mission_outcome(graph, mission)
    blockers = _failed_review_blockers(graph, mission)
    if outcome.get("blocked_reason") and len(blockers) < _BLOCKER_LIMIT:
        blockers.append(str(outcome["blocked_reason"])[:_BLOCKER_CHARS])
    return {
        "mission_id": mission.id,
        "goal": str(payload.get("goal") or "")[:_GOAL_CHARS],
        "score": round(score, 3),
        "signals": sorted(signals),
        "outcome": outcome.get("outcome"),
        "engine": payload.get("engine"),
        "duration_minutes": outcome.get("duration_minutes"),
        "cost_usd": _cost(graph, mission),
        "blockers": blockers,
        "near_duplicate": round(score, 3) >= _NEAR_DUPLICATE,
    }


def _mission_outcome(graph: Graph, mission: Node) -> dict:
    """State label from the operational table, merge truth from Receipts."""
    rows = graph.mission_rows(mission_id=mission.id, tolerate_missing=True)
    row = rows[0] if rows else None
    if row is None:
        return {"outcome": None}

    outcome = str(row["state"] or "")
    if outcome in _ACTIVE_STATES:
        outcome = "ACTIVE"
    merge_receipt = _merge_receipt(graph, mission)
    if merge_receipt is not None:
        outcome = "MERGED"

    duration = None
    started = parse_timestamp(mission.created_at)
    # For merged missions the merge Receipt marks when the work actually
    # settled; updated_at moves again on the later close-out transition
    # (merge_finalized) and would inflate the duration shown to the Oracle
    # and on approval cards.
    settled = None
    if merge_receipt is not None:
        settled = parse_timestamp(merge_receipt.created_at)
    if settled is None:
        settled = parse_timestamp(row["updated_at"])
    if started is not None and settled is not None:
        minutes = int((settled - started).total_seconds() // 60)
        if minutes >= 0:
            duration = minutes
    return {
        "outcome": outcome or None,
        "duration_minutes": duration,
        "blocked_reason": row["blocked_reason"],
    }


def _merge_receipt(graph: Graph, mission: Node) -> Node | None:
    run_ids = {node.id for _, node in graph.neighbors(
        mission.id, edge_type="executed_as", direction="out")
        if node.type == "Run"}
    if not run_ids:
        return None
    for run_id in run_ids:
        run = graph.get(run_id)
        if run is None:
            continue
        for _, pr in graph.neighbors(run_id, edge_type="delivered_as",
                                     direction="out"):
            for _, receipt in graph.neighbors(pr.id, edge_type="receipt_of",
                                              direction="in"):
                if receipt.payload.get("effect") == "merge":
                    return receipt
    return None


def _merged(graph: Graph, mission: Node) -> bool:
    return _merge_receipt(graph, mission) is not None


def _failed_review_blockers(graph: Graph, mission: Node) -> list[str]:
    blockers: list[str] = []
    for _, run in graph.neighbors(mission.id, edge_type="executed_as",
                                  direction="out"):
        if run.type != "Run":
            continue
        for _, review in graph.neighbors(run.id, edge_type="reviewed_by",
                                         direction="out"):
            if review.type != "Review" or review.payload.get("approve"):
                continue
            for blocker in review.payload.get("blockers") or []:
                text = str(blocker)[:_BLOCKER_CHARS]
                if text and text not in blockers:
                    blockers.append(text)
                if len(blockers) >= _BLOCKER_LIMIT:
                    return blockers
    return blockers


def _cost(graph: Graph, mission: Node) -> float | None:
    try:
        cost = mission_usage(graph, mission).get("observed_cost_usd")
    except Exception:
        return None
    if isinstance(cost, (int, float)) and not isinstance(cost, bool):
        return round(float(cost), 2)
    return None
