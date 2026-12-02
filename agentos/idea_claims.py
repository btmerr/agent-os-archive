"""Shared read model for whether an Idea lifecycle remains claimed."""

from __future__ import annotations

from collections.abc import Callable
from typing import Protocol

from .graph import Node
from .transitions import FINAL_STATES


class IdeaReads(Protocol):
    """The graph reads the claim rules use.

    A ProjectGraph and one transaction's bounded store both provide them.
    """

    def get(self, node_id: str) -> Node | None: ...

    def neighbors(self, node_id: str, **options) -> list[tuple]: ...


def conversation_heads(graph: IdeaReads, node: Node) -> list[Node]:
    """Return every current head of one append-only Conversation history."""
    heads, frontier, seen = [], [node], set()
    while frontier:
        candidate = frontier.pop()
        if candidate.id in seen:
            continue
        seen.add(candidate.id)
        newer = [
            linked for _, linked in graph.neighbors(
                candidate.id, edge_type="supersedes", direction="in")
            if linked.type == "Conversation"
        ]
        if newer:
            frontier.extend(newer)
        else:
            heads.append(candidate)
    return heads


def current_idea_conversations(
    graph: IdeaReads, lifecycle_ids: set[str],
) -> list[Node]:
    """Return current non-failed planning Conversations for one lifecycle."""
    current: dict[str, Node] = {}
    for lifecycle_id in lifecycle_ids:
        for _, node in graph.neighbors(
                lifecycle_id, edge_type="derived_from", direction="in"):
            if node.type != "Conversation":
                continue
            for candidate in conversation_heads(graph, node):
                if candidate.payload.get("status") not in ("failed", "delivered"):
                    current[candidate.id] = candidate
    return list(current.values())


def _delivery_requeue(graph: IdeaReads, lifecycle_ids: set[str]) -> str:
    """Newest revision a recorded delivery appended, or "" when none exists."""
    newest = ""
    for identity in lifecycle_ids:
        node = graph.get(identity)
        if (node is not None and node.provenance.get("delivered_from")
                and node.id > newest):
            newest = node.id
    return newest


def has_live_mission_claim(
    graph: IdeaReads, lifecycle_ids: set[str],
    mission_state: Callable[[str], str | None],
) -> bool:
    """Whether a Conversation on this lifecycle can still make progress."""
    requeued: str | None = None
    for conversation in current_idea_conversations(graph, lifecycle_ids):
        missions = [
            node for _, node in graph.neighbors(
                conversation.id, edge_type="proposes", direction="out")
            if node.type == "Mission"
        ]
        if not missions:
            if requeued is None:
                # Read only for a turn with no Build: this runs for every
                # Idea on each backlog read, and one read per revision
                # doubled that route's statements (688be44d).
                requeued = _delivery_requeue(graph, lifecycle_ids)
            if conversation.id < requeued:
                # A turn that proposed nothing before a merge returned the
                # Idea to the queue. Found live 2026-11-10: such a turn kept
                # the remaining scope unplannable for days.
                continue
            return True
        if any(mission_state(mission.id) not in FINAL_STATES
               for mission in missions):
            return True
    return False
