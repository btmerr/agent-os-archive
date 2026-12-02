"""Skill-opportunity projection over the artifact graph.

Repeated work is a fact already in the graph: the same paths and modules show
up in Mission after Mission, in the prompts their Runs carried and in the
commands their Evidence verified. This module reads that back as ranked skill
candidates — "you have done this three times across two repositories" — so the
repetition becomes visible before it becomes habit.

The projection is computed in memory and cached nowhere. `scan()` appends no
node and no edge, on any input; the graph is byte-identical before and after.
`record_candidate()` is the one write path, reached only when a caller asks for
it explicitly, and it appends a single Memory using the existing contract — no
new node type, no new edge type, no widened MEMORY_KINDS.

Tokens come from `agentos.cooccurrence`, which already decided what a
path/module token is for this graph. A second tokenizer would be a second
answer to the same question.
"""

from __future__ import annotations
from .storage.node_reads import iter_select

import hashlib

from .cooccurrence import mission_tokens, path_module_tokens_from_text
from .graph import Graph, Node

TAG = "skill-candidate"
SIGNATURE_TAG_PREFIX = "signature:"
CHOICES = frozenset({"adopted", "dismissed"})

_MISSION_LIMIT = 500
# A cluster is only interesting once the work has actually repeated.
_MIN_MEMBERS = 3
_MIN_MISSIONS = 2
# One- and two-character tokens ("py", "js", "a") match everything and name
# nothing; they would cluster unrelated artifacts into a single blob.
_MIN_TOKEN_LENGTH = 3


class _Member:
    """One artifact in a cluster, carrying the Mission it belongs to."""

    __slots__ = ("node_id", "node_type", "mission_id", "repo_root", "tokens",
                 "goal")

    def __init__(
        self,
        node_id: str,
        node_type: str,
        mission_id: str,
        repo_root: str,
        tokens: set[str],
        goal: str = "",
    ) -> None:
        self.node_id = node_id
        self.node_type = node_type
        self.mission_id = mission_id
        self.repo_root = repo_root
        self.tokens = tokens
        self.goal = goal


def scan(graph: Graph, *, limit: int = 500) -> list[dict]:
    """Ranked skill candidates for repeated work. Writes nothing, ever.

    Clusters Mission nodes together with the Run and Evidence nodes attached to
    them by asserted `executed_as`/`produced` edges. A cluster qualifies at
    `_MIN_MEMBERS` artifacts drawn from `_MIN_MISSIONS` distinct Missions.
    Candidates already recorded (adopted or dismissed) are suppressed, so a
    settled candidate never resurfaces.
    """
    members = _members(graph, limit=limit)
    if not members:
        return []

    # token -> the artifacts carrying it. Tokens with an identical member set
    # describe the same repetition, so they collapse into one cluster whose
    # defining tokens are all of them.
    by_token: dict[str, set[str]] = {}
    for member in members.values():
        for token in member.tokens:
            if len(token) < _MIN_TOKEN_LENGTH:
                continue
            by_token.setdefault(token, set()).add(member.node_id)

    clusters: dict[frozenset[str], list[str]] = {}
    for token, member_ids in by_token.items():
        if len(member_ids) < _MIN_MEMBERS:
            continue
        clusters.setdefault(frozenset(member_ids), []).append(token)

    suppressed = recorded_signatures(graph)
    candidates: list[dict] = []
    for member_ids, tokens in clusters.items():
        candidate = _candidate(members, member_ids, tokens)
        if candidate is None or candidate["signature"] in suppressed:
            continue
        candidates.append(candidate)

    # Cross-repo clusters first (work repeated across repositories is the real
    # skill); then member count, then overlap weight. The signature breaks
    # remaining ties so the order never depends on insertion order.
    candidates.sort(key=lambda c: (
        0 if len(c["repository_roots"]) > 1 else 1,
        -c["member_count"],
        -c["weight"],
        c["signature"],
    ))
    return candidates


def record_candidate(
    graph: Graph, candidate: dict, *, actor: str, choice: str,
) -> dict:
    """Settle one candidate as a durable Memory. The only write path here.

    Appends exactly one Memory node (kind=constraint, tagged `skill-candidate`
    with the choice and signature) linked `derived_from` to each member
    Mission. Nothing else is created, and the candidate is suppressed from
    every later scan by its signature.
    """
    if choice not in CHOICES:
        raise ValueError(f"skillscan.choice_invalid: {choice}")
    if not isinstance(candidate, dict):
        raise ValueError("skillscan.candidate_invalid")
    signature = str(candidate.get("signature") or "").strip()
    if not signature:
        raise ValueError("skillscan.signature_required")
    if not isinstance(actor, str) or not actor.strip():
        raise ValueError("skillscan.actor_required")

    name = str(candidate.get("name") or signature)
    roots = [str(root) for root in candidate.get("repository_roots") or []]
    occurrences = int(candidate.get("occurrences") or 0)
    missions = [str(mid) for mid in candidate.get("missions") or []]
    primary_root = roots[0] if roots else ""

    statement = (
        f"Skill candidate '{name}' {choice}: repeated work seen in "
        f"{occurrences} missions across {len(roots) or 1} "
        f"{'repository' if len(roots) <= 1 else 'repositories'}."
    )
    detail_lines = [f"repository_roots: {', '.join(roots) or '(none)'}"]
    for goal in candidate.get("sample_goals") or []:
        detail_lines.append(f"sample goal: {goal}")

    with graph.transaction() if hasattr(graph, 'database') else graph.lock:
        memory = graph.put_node(
            "Memory",
            {
                "scope": {"repo_root": primary_root, "slug": None},
                "kind": "constraint",
                "statement": statement,
                "detail": "\n".join(detail_lines),
                "tags": [TAG, choice, SIGNATURE_TAG_PREFIX + signature],
                "source": {
                    "node_id": missions[0] if missions else "",
                    "node_type": "Mission" if missions else "skillscan",
                    "mission_id": missions[0] if missions else None,
                },
            },
            {"creator": actor},
        )
        for mission_id in missions:
            graph.put_edge(memory.id, mission_id, "derived_from")

    return {
        "memory_id": memory.id,
        "signature": signature,
        "choice": choice,
        "name": name,
        "missions": missions,
        "created_at": memory.created_at,
    }


def recorded_signatures(graph: Graph) -> set[str]:
    """Signatures already settled by a non-superseded skill-candidate Memory.

    A correction is a new Memory linked by `supersedes`, so a superseded record
    no longer suppresses — the candidate legitimately comes back.
    """
    out: set[str] = set()
    from .storage.node_reads import select
    for node in iter_select(graph, 'Memory', tags=(TAG,)):
        payload = node.payload if isinstance(node.payload, dict) else {}
        tags = payload.get("tags") or []
        if not isinstance(tags, (list, tuple)) or TAG not in tags:
            continue
        signatures = [
            str(tag)[len(SIGNATURE_TAG_PREFIX):] for tag in tags
            if isinstance(tag, str) and tag.startswith(SIGNATURE_TAG_PREFIX)
        ]
        if not signatures:
            continue
        if graph.neighbors(node.id, edge_type="supersedes", direction="in"):
            continue
        out.update(sig for sig in signatures if sig)
    return out


def signature_of(tokens) -> str:
    """Stable hash over the defining tokens: sorted, so insertion order-free."""
    joined = "\n".join(sorted(set(tokens)))
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()[:16]


def _members(graph: Graph, *, limit: int) -> dict[str, _Member]:
    """Mission artifacts plus their Runs and Evidence, keyed by node id."""
    members: dict[str, _Member] = {}
    for mission in graph.nodes_of_type("Mission", limit=max(1, int(limit))):
        payload = mission.payload if isinstance(mission.payload, dict) else {}
        repo = payload.get("repository") or {}
        root = ""
        if isinstance(repo, dict):
            root = str(repo.get("root") or "").strip().rstrip("/")
        tokens = mission_tokens(graph, mission)
        if tokens:
            members[mission.id] = _Member(
                mission.id, mission.type, mission.id, root, tokens,
                str(payload.get("goal") or "").strip(),
            )
        for run in _linked(graph, mission.id, "executed_as", "Run"):
            run_tokens = _run_tokens(run)
            if run_tokens:
                members[run.id] = _Member(
                    run.id, run.type, mission.id, root, run_tokens,
                )
            for evidence in _linked(graph, run.id, "produced", "Evidence"):
                evidence_tokens = _evidence_tokens(evidence)
                if evidence_tokens:
                    members[evidence.id] = _Member(
                        evidence.id, evidence.type, mission.id, root,
                        evidence_tokens,
                    )
    return members


def _linked(graph: Graph, node_id: str, edge_type: str, node_type: str) -> list[Node]:
    return [
        node for _, node in graph.neighbors(
            node_id, edge_type=edge_type, direction="out", kind="asserted",
        )
        if node.type == node_type
    ]


def _run_tokens(run: Node) -> set[str]:
    """Only the prompt: `run_dir` and allocation paths are state-root noise
    shared by every run, and would cluster unrelated missions together."""
    payload = run.payload if isinstance(run.payload, dict) else {}
    return path_module_tokens_from_text(str(payload.get("prompt") or ""))


def _evidence_tokens(evidence: Node) -> set[str]:
    """Only the verification argv — what was actually checked. stdout/stderr
    tails and log paths are run-local noise."""
    payload = evidence.payload if isinstance(evidence.payload, dict) else {}
    parts: list[str] = []
    for observation in payload.get("observations") or []:
        if not isinstance(observation, dict):
            continue
        argv = observation.get("argv") or []
        if isinstance(argv, (list, tuple)):
            parts.extend(str(arg) for arg in argv)
    return path_module_tokens_from_text(" ".join(parts))


def _candidate(
    members: dict[str, _Member], member_ids: frozenset[str], tokens: list[str],
) -> dict | None:
    member_list = [members[mid] for mid in sorted(member_ids)]
    mission_ids = sorted({member.mission_id for member in member_list})
    if len(member_list) < _MIN_MEMBERS or len(mission_ids) < _MIN_MISSIONS:
        return None

    defining = sorted(set(tokens))
    roots = sorted({member.repo_root for member in member_list if member.repo_root})

    # Overlap density: how much of the members' combined vocabulary is the
    # shared part. Higher means the artifacts are about the same thing.
    union: set[str] = set()
    for member in member_list:
        union |= member.tokens
    weight = len(defining) / len(union) if union else 0.0

    # One or two mission goals as the human-readable justification.
    goals: list[str] = []
    for member in member_list:
        if member.node_type != "Mission" or not member.goal:
            continue
        if member.goal not in goals:
            goals.append(member.goal)
        if len(goals) == 2:
            break

    return {
        "name": _name(defining),
        "signature": signature_of(defining),
        "tokens": defining,
        "occurrences": len(mission_ids),
        "repository_roots": roots,
        "members": [member.node_id for member in member_list],
        "member_count": len(member_list),
        "missions": mission_ids,
        "sample_goals": goals,
        "weight": float(weight),
    }


def _name(tokens: list[str]) -> str:
    """The most specific defining tokens read as the name of the work.

    Path- and module-shaped tokens (`agentos/service.py`, `agentos.graph`) say
    far more than the bare segments they expand into, so they sort first.
    """
    ranked = sorted(tokens, key=lambda t: (
        0 if ("/" in t or "." in t) else 1, -len(t), t,
    ))
    return " + ".join(ranked[:3]) if ranked else "(unnamed)"
