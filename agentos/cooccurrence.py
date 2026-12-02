"""Co-occurrence derived-edge pass for the artifact graph.

Maintains kind=derived method=cooccurrence edges between Mission nodes that
share path/module/goal tokens, via an inverted token index (token -> mission
set) instead of an all-pairs scan. Derived edges are never authority:
neighbors/lineage default to asserted-only, and this pass only writes derived
edges of an existing type (derived_from).

Repository-root tokens (the repo root path and its basename) are deliberately
excluded from matching evidence: in a mono-repo every mission shares them, so
counting them turned the derived graph into an almost-complete pairwise mesh
(the deep audit's named 99%-density cause). A pair now needs shared
non-root tokens to earn an edge at all.

Two entry points write edges:

- ``rebuild_cooccurrence`` — full recovery/first-run pass. Clears the cache
  and replays ``_settle_locked`` for every Mission in creation order, so it
  produces exactly the edge set incremental settlement would have produced
  had every mission settled in that order.
- ``settle_mission`` — the incremental, per-transition entry point. Indexes
  one newly-settled mission and scores only the candidates it shares a
  non-root token with; never clears or reconsiders any other mission.

Both bound each mission to at most ``TOP_K`` derived edges, ever — once a
mission (or its candidate) holds ``TOP_K`` edges, no further edge is written
for that side. Edges are append-only (the graph has no per-edge delete), so
"bounded" here means "never inserted past the cap," not "always the globally
optimal top-k as of this instant."
"""

from __future__ import annotations

import re
import threading
import traceback
import weakref
from dataclasses import dataclass, field

from .graph import Graph, Node

METHOD = "cooccurrence"
_MISSION_LIMIT = 500

#: Bound on derived cooccurrence edges recorded per mission, enforced on
#: both endpoints of every candidate edge. _related_missions only ever
#: surfaces 5; the unbounded pairwise mesh this module replaces made every
#: read path (and every future rebuild) pay for edges nobody consulted. 8
#: gives _related_missions headroom to drop stale/duplicate neighbors while
#: still keeping the cache small and the candidate scan cheap.
TOP_K = 8

#: Minimum shared non-root tokens before a pair earns a derived edge. One
#: shared token is frequently coincidence (a common word that slipped
#: through the path/module regexes); two independent tokens corroborate a
#: real overlap. Repository-root tokens never count toward this threshold
#: at all — see the module docstring.
MIN_SHARED_TOKENS = 2

#: Once a single token's posting list reaches this many missions, it stops
#: growing and stops being used for candidate generation. A bare, very
#: common token (a file extension like "py" shared by most of a Python
#: repo's missions) is no more selective than the repository root was —
#: without a cap its posting list would eventually cover most of the
#: mission set, making candidate generation linear in the mission count
#: again. It still counts toward a pair's shared-token score once a
#: candidate is found through a more selective token. Large enough that a
#: real shared-subsystem cluster (dozens of missions) is never truncated;
#: small enough that a repo-wide-common token can't degrade candidate
#: generation.
_INDEX_FANOUT_CAP = 64

# Path-ish runs: segments joined by / (agentos/web/app.js).
_PATH_RE = re.compile(r"[a-z0-9_.-]+(?:/[a-z0-9_.-]+)+")
# Dotted modules: agentos.service, agentos.web.app (2+ segments).
_MODULE_RE = re.compile(r"\b[a-z_][a-z0-9_]*(?:\.[a-z_][a-z0-9_]*)+\b")
# Bare filename with a short extension: cooccurrence.py, app.js.
_FILE_RE = re.compile(r"\b[a-z0-9_-]+\.[a-z0-9]{1,5}\b")
# Alphanumeric path segment (for splitting known paths).
_SEGMENT_RE = re.compile(r"[a-z0-9_][a-z0-9_-]*")


@dataclass
class SettleResult:
    """Instrumentation for one settle: never inspect wall-clock instead."""

    edges_added: int
    #: Number of candidate missions actually scored (shared >=1 non-root
    #: token) — the operation-count proof that settlement is subquadratic:
    #: this is bounded by inverted-index posting-list fan-out, not by the
    #: total mission count.
    candidates_scored: int


@dataclass
class _IndexState:
    """Process-memory candidate index for one settlement. Not durable — each
    settlement rewarms it from existing Mission nodes (``_warm_state``); the
    graph's edges remain the durable record.

    ``settled`` is tracked separately from ``tokens``: warming populates
    ``tokens``/``index`` for every existing mission (candidate generation
    needs their tokens), but does NOT mark them settled — warming does not
    know whether a mission already had its own scoring pass, only that its
    tokens exist. A mission is only ever added to ``settled`` by actually
    running ``_settle_locked`` for it. Conflating the two would let a cold
    -process warm silently short-circuit a mission's own first real settle
    (its Node already exists, so warming would index it) into a no-op.
    """

    tokens: dict[str, frozenset[str]] = field(default_factory=dict)
    index: dict[str, set[str]] = field(default_factory=dict)
    settled: set[str] = field(default_factory=set)


def rebuild_cooccurrence(graph: Graph) -> int:
    """Replace the co-occurrence derived edges in one pass. Returns edge count.

    Never writes asserted edges or new node/edge types. Idempotent: a second
    call yields the same logical pairs and weights. The native rebuild scores
    outside the workspace writer lock and publishes the replacement in one
    transaction, so readers see either the prior cache or the whole new one.
    """
    if not _keeps_cache(graph):
        return 0
    from .storage.cooccurrence import rebuild
    return rebuild(graph)


def _keeps_cache(graph: Graph) -> bool:
    """Whether the graph keeps a co-occurrence cache.

    Only the native store does. The legacy SQLite graph, now used only by
    tests, lost its cache path in a5cde905; settling there raised, so every
    terminal Build on it raised a "Review required" card in place of its
    notice (2026-11-09: test_state_notifications, test_auto_merge,
    test_service_loop).
    """
    from .storage.project_graph import ProjectGraph
    return isinstance(graph, ProjectGraph)


def settle_mission(graph: Graph, mission_id: str) -> SettleResult:
    """Incremental entry point: index one settling mission and score only
    the candidates it shares a non-root token with.

    Subquadratic by construction — candidate generation costs one inverted
    -index lookup per token the settling mission has, not a scan of every
    other mission. Never clears or reconsiders any other mission's edges,
    so a burst of settlements does no more work than the sum of each one's
    own (small, bounded) candidate set.
    """
    if not _keeps_cache(graph):
        return SettleResult(edges_added=0, candidates_scored=0)
    from .storage.cooccurrence import settle_mission as native_settle
    return native_settle(graph, mission_id)


def _warm_state(graph: Graph) -> _IndexState:
    """Rebuild the in-memory candidate index from existing Mission nodes,
    without touching graph edges. A fresh process has no index yet, but the
    edges already on disk are trusted as correct (written by a prior
    rebuild_cooccurrence or settle_mission run) — warming only restores the
    lookup structure future settlements need, it does not re-derive them."""
    state = _IndexState()
    for mission in graph.nodes_of_type(
            "Mission", limit=_MISSION_LIMIT, newest_first=False):
        tokens = matchable_tokens(graph, mission)
        state.tokens[mission.id] = tokens
        _index_tokens(state, mission.id, tokens)
    return state


def _index_tokens(state: _IndexState, mission_id: str, tokens: frozenset[str]) -> None:
    for tok in tokens:
        posting = state.index.setdefault(tok, set())
        if len(posting) < _INDEX_FANOUT_CAP:
            posting.add(mission_id)


def _settle_locked(
    graph: Graph, state: _IndexState, mission: Node,
) -> SettleResult:
    mission_id = mission.id
    if mission_id in state.settled:
        # A prior settle (in this process) already ran the full scoring
        # pass for this mission. Mission nodes are immutable, so its token
        # set cannot have changed and nothing new could be found. Warming
        # alone never sets `settled` (see _IndexState), so a mission's own
        # very first settle_mission call is never skipped by this check.
        return SettleResult(edges_added=0, candidates_scored=0)

    tokens = state.tokens.get(mission_id)
    if tokens is None:
        tokens = matchable_tokens(graph, mission)
        state.tokens[mission_id] = tokens
    if not tokens:
        state.settled.add(mission_id)
        return SettleResult(edges_added=0, candidates_scored=0)

    candidate_ids: set[str] = set()
    for tok in tokens:
        candidate_ids.update(state.index.get(tok, ()))
    candidate_ids.discard(mission_id)

    scored: list[tuple[float, str, frozenset[str]]] = []
    candidates_scored = 0
    for candidate_id in candidate_ids:
        candidate_tokens = state.tokens.get(candidate_id)
        if not candidate_tokens:
            continue
        candidates_scored += 1
        shared = tokens & candidate_tokens
        if len(shared) < MIN_SHARED_TOKENS:
            continue
        union = tokens | candidate_tokens
        weight = len(shared) / len(union)
        scored.append((weight, candidate_id, frozenset(shared)))
    # Deterministic order: highest weight first, mission id breaks ties.
    scored.sort(key=lambda item: (-item[0], item[1]))

    existing = _derived_neighbor_ids(graph, mission_id)
    my_count = len(existing)
    edges_added = 0
    for weight, candidate_id, _shared in scored:
        if my_count >= TOP_K:
            break
        if candidate_id in existing:
            continue
        if len(_derived_neighbor_ids(graph, candidate_id)) >= TOP_K:
            continue
        src_id, dst_id = sorted((mission_id, candidate_id))
        graph.put_edge(
            src_id, dst_id, "derived_from",
            kind="derived", method=METHOD, weight=float(weight),
        )
        edges_added += 1
        my_count += 1

    _index_tokens(state, mission_id, tokens)
    state.settled.add(mission_id)

    return SettleResult(edges_added=edges_added, candidates_scored=candidates_scored)


def _derived_neighbor_ids(graph: Graph, mission_id: str) -> set[str]:
    return {
        node.id
        for edge, node in graph.neighbors(
            mission_id, edge_type="derived_from", direction="both",
            kind="derived",
        )
        if edge.method == METHOD
    }


def explain(graph: Graph, mission_id_a: str, mission_id_b: str) -> tuple[str, ...]:
    """Deterministic, sorted non-root tokens two missions share.

    Recomputed on demand from the (immutable, append-only) Mission nodes
    rather than cached, so it stays correct for edges written by a prior
    process — nothing about the match explanation depends on process
    -memory index state.
    """
    a = matchable_tokens(graph, graph.require(mission_id_a))
    b = matchable_tokens(graph, graph.require(mission_id_b))
    return tuple(sorted(a & b))


_REBUILD_STATE_LOCK = threading.Lock()
_REBUILD_PENDING: weakref.WeakSet[Graph] = weakref.WeakSet()
_REBUILD_RUNNING: weakref.WeakSet[Graph] = weakref.WeakSet()
_REBUILD_STOPPING: weakref.WeakSet[Graph] = weakref.WeakSet()
_REBUILD_WORKERS: weakref.WeakKeyDictionary[Graph, threading.Thread] = (
    weakref.WeakKeyDictionary())


def schedule_rebuild(graph: Graph) -> threading.Thread | None:
    """Fire-and-forget background rebuild; never raises to the caller.

    The rebuild itself is the redesigned bounded pass, but the lifecycle
    contract is unchanged from before the redesign (the server shutdown
    path and the gate lane both pin it): debounced per graph — while a
    rebuild runs, further calls coalesce into exactly one follow-up pass —
    and once ``shutdown_rebuild`` has stopped a graph, scheduling returns
    ``None`` instead of relaunching.
    """
    with _REBUILD_STATE_LOCK:
        if graph in _REBUILD_STOPPING:
            return None
        _REBUILD_PENDING.add(graph)
        if graph in _REBUILD_RUNNING:
            return _REBUILD_WORKERS.get(graph)
        _REBUILD_RUNNING.add(graph)

    def _run() -> None:
        try:
            while True:
                # Exit check and RUNNING hand-off are atomic: a scheduler
                # that adds PENDING either sees RUNNING (worker still looping
                # and will drain it) or spawns a fresh worker — never neither.
                with _REBUILD_STATE_LOCK:
                    if (graph in _REBUILD_STOPPING
                            or graph not in _REBUILD_PENDING):
                        _REBUILD_RUNNING.discard(graph)
                        return
                    _REBUILD_PENDING.discard(graph)
                try:
                    rebuild_cooccurrence(graph)
                except Exception:
                    traceback.print_exc()
        finally:
            with _REBUILD_STATE_LOCK:
                _REBUILD_RUNNING.discard(graph)
                worker = _REBUILD_WORKERS.get(graph)
                if worker is threading.current_thread():
                    _REBUILD_WORKERS.pop(graph, None)

    worker = threading.Thread(
        target=_run, daemon=True, name="cooccurrence-rebuild",
    )
    with _REBUILD_STATE_LOCK:
        if graph in _REBUILD_STOPPING:
            _REBUILD_PENDING.discard(graph)
            _REBUILD_RUNNING.discard(graph)
            return None
        _REBUILD_WORKERS[graph] = worker
        worker.start()
    return worker


def shutdown_rebuild(graph: Graph) -> None:
    """Prevent new rebuilds and join the graph's current worker."""
    with _REBUILD_STATE_LOCK:
        _REBUILD_STOPPING.add(graph)
        _REBUILD_PENDING.discard(graph)
        worker = _REBUILD_WORKERS.get(graph)
    if worker is threading.current_thread():
        raise RuntimeError("co-occurrence worker cannot join itself")
    if worker is not None:
        worker.join()
    with _REBUILD_STATE_LOCK:
        if worker is not None and worker.is_alive():
            raise RuntimeError("co-occurrence worker did not stop")
        _REBUILD_RUNNING.discard(graph)
        _REBUILD_WORKERS.pop(graph, None)


def mission_tokens(graph: Graph, mission: Node) -> set[str]:
    """Token set for one Mission: repo root, writable paths, goal, linked text."""
    tokens: set[str] = set(_root_tokens(mission))
    payload = mission.payload if isinstance(mission.payload, dict) else {}

    for path in payload.get("writable_paths") or []:
        tokens.update(tokens_from_path(str(path)))

    goal = str(payload.get("goal") or "")
    tokens.update(path_module_tokens_from_text(goal))

    for text in _linked_texts(graph, mission):
        tokens.update(path_module_tokens_from_text(text))

    return tokens


def matchable_tokens(graph: Graph, mission: Node) -> set[str]:
    """mission_tokens() minus repository-root evidence — the only token set
    the cooccurrence match/score/index pipeline ever looks at. See the
    module docstring for why root tokens are excluded."""
    return mission_tokens(graph, mission) - _root_tokens(mission)


def _root_tokens(mission: Node) -> set[str]:
    """Exact root (+ basename) tokens. Not exploded into path segments —
    absolute prefixes (/Users/.../repos) are shared across unrelated
    missions and would pollute matching even worse than the whole-root
    token does."""
    tokens: set[str] = set()
    payload = mission.payload if isinstance(mission.payload, dict) else {}
    repo = payload.get("repository") or {}
    if isinstance(repo, dict):
        root = str(repo.get("root") or "").strip()
        if root:
            root_norm = root.rstrip("/").lower().replace("\\", "/")
            tokens.add(root_norm)
            base = root_norm.rsplit("/", 1)[-1]
            if base:
                tokens.add(base)
    return tokens


def tokens_from_path(path: str) -> set[str]:
    """Path segments, file stems, and dotted module-like names from a path."""
    if not path:
        return set()
    lower = path.strip().lower().replace("\\", "/")
    tokens: set[str] = set()
    if lower:
        tokens.add(lower.rstrip("/"))
    for segment in lower.split("/"):
        if not segment or segment in {".", ".."}:
            continue
        tokens.update(_expand_segment(segment))
    return tokens


def path_module_tokens_from_text(text: str) -> set[str]:
    """Path/module-like tokens from free text (not every English word)."""
    if not text:
        return set()
    lower = text.lower()
    tokens: set[str] = set()
    for match in _PATH_RE.finditer(lower):
        tokens.update(tokens_from_path(match.group(0)))
    for match in _MODULE_RE.finditer(lower):
        tokens.update(_expand_module(match.group(0)))
    for match in _FILE_RE.finditer(lower):
        tokens.update(_expand_segment(match.group(0)))
    return tokens


def _expand_segment(segment: str) -> set[str]:
    """One path segment: itself, stem, extension pieces, alnum runs."""
    tokens: set[str] = set()
    if not segment:
        return tokens
    tokens.add(segment)
    if "." in segment:
        parts = segment.split(".")
        for part in parts:
            if part and _SEGMENT_RE.fullmatch(part):
                tokens.add(part)
        # file stem (cooccurrence.py → cooccurrence)
        if len(parts) >= 2 and 1 <= len(parts[-1]) <= 5:
            stem = ".".join(parts[:-1])
            if stem:
                tokens.add(stem)
        # dotted module prefixes (a.b.c → a, a.b)
        if all(_SEGMENT_RE.fullmatch(p) or p == "" for p in parts if p):
            tokens.update(_expand_module(segment))
    for run in _SEGMENT_RE.findall(segment):
        tokens.add(run)
    return tokens


def _expand_module(name: str) -> set[str]:
    tokens: set[str] = {name}
    parts = [p for p in name.split(".") if p]
    for part in parts:
        tokens.add(part)
    for i in range(1, len(parts)):
        tokens.add(".".join(parts[:i]))
    return tokens


def _linked_texts(graph: Graph, mission: Node) -> list[str]:
    """Texts from Idea/Conversation nodes linked by asserted edges only.

    Conversation --proposes--> Mission, Conversation --derived_from--> Idea,
    and the Conversation supersedes chain for prior turns.
    """
    texts: list[str] = []
    seen_nodes: set[str] = set()
    proposers = graph.neighbors(
        mission.id, edge_type="proposes", direction="in", kind="asserted",
    )
    for _, convo in proposers:
        if convo.type != "Conversation":
            continue
        for node in _conversation_chain(graph, convo):
            if node.id in seen_nodes:
                continue
            seen_nodes.add(node.id)
            texts.extend(_conversation_turn_texts(node))
            for _, idea in graph.neighbors(
                node.id, edge_type="derived_from", direction="out",
                kind="asserted",
            ):
                if idea.type != "Idea" or idea.id in seen_nodes:
                    continue
                seen_nodes.add(idea.id)
                text = idea.payload.get("text") if isinstance(idea.payload, dict) else None
                if text:
                    texts.append(str(text))
    return texts


def _conversation_chain(graph: Graph, start: Node) -> list[Node]:
    """Walk supersedes both directions to gather Conversation versions."""
    seen = {start.id}
    out: list[Node] = [start]
    frontier = [start]
    while frontier:
        current = frontier.pop()
        for direction in ("out", "in"):
            for _, node in graph.neighbors(
                current.id, edge_type="supersedes", direction=direction,
                kind="asserted",
            ):
                if node.type != "Conversation" or node.id in seen:
                    continue
                seen.add(node.id)
                out.append(node)
                frontier.append(node)
    return out


def _conversation_turn_texts(node: Node) -> list[str]:
    texts: list[str] = []
    turns = node.payload.get("turns") if isinstance(node.payload, dict) else None
    if not isinstance(turns, list):
        return texts
    for turn in turns:
        if isinstance(turn, dict) and turn.get("text"):
            texts.append(str(turn["text"]))
    return texts
