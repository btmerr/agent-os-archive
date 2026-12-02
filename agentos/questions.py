"""Every open owner question, in one bounded, ordered list.

Two producers ask the owner something: Decision cards (``kind`` ``choice``,
answered by picking one of the card's options) and planning conversations
whose planner is waiting on an answer to its question batch (``kind``
``text``, answered in words). This module projects both into one item shape
that carries everything a card renders, so a client needs no second read.

Items are ordered by tier (BLOCKED, then NEEDS-YOU, then FYI) and oldest
first within a tier; at most ``QUESTION_LIMIT`` are returned, with the full
``total`` and a ``truncated`` flag. A Decision's tier is
``attention.notification_tier_for_decision`` for that card; a planning
question is always NEEDS-YOU. ``raise_question`` also records a validated
owner_question Decision; answers use the existing Decision answer path.

Each item also tells its viewer whether they may answer it: ``can_answer``,
and when that is false a plain ``can_answer_reason`` and an ``answer_at``
naming where to answer instead. ``answer_refusal`` is the one rule, and the
Agent API answer route applies the same rule before it records anything.
"""

from __future__ import annotations

from typing import Any, Mapping

from . import attention, brain_delegation, product_core
from .brain_trust import GOAL_RATIFICATION_KIND, OWNER_ONLY_DECISION_KINDS
from .intent_trace import resolve_conversation_idea, resolve_origin_idea
from .mission_contract import mission_contract
from .product_copy import consumer_title
from .projections import node_ref

QUESTION_LIMIT = 50
KIND_CHOICE = "choice"
KIND_TEXT = "text"
TIER_ORDER = (attention.TIER_BLOCKED, attention.TIER_NEEDS_YOU, attention.TIER_FYI)

PLANNING_WHY_NOW = (
    "The planner asked these questions and is waiting on your answer "
    "before it proposes a mission.")
PLANNING_CONSEQUENCE = (
    "Planning stays paused and no mission is proposed for this idea "
    "until you answer.")

REFUSAL_READ_ONLY = "insufficient_scope"
REFUSAL_OWNER_CHANNEL = "decision.owner_channel_required"
REFUSAL_BROWSER_ONLY = "decision.browser_only"
ANSWER_AT_BROWSER = "the owner's browser"
ANSWER_AT_OWNER_CHANNEL = "the owner's browser or a device the owner marked"
ANSWER_AT_WRITER = "the browser or a full-scope token"


def _question_text(value: object, field: str) -> str:
    from .service import ServiceError
    if not isinstance(value, str) or not value.strip():
        raise ServiceError("owner_question.invalid", f"{field} must be non-empty text")
    return value.strip()


def _question_body(graph, body: object) -> tuple:
    """Validate every field and target before the first graph write."""
    from .service import ServiceError
    invalid = lambda detail: ServiceError("owner_question.invalid", detail)
    if not isinstance(body, Mapping):
        raise invalid("body must be an object")
    title = _question_text(body.get("title"), "title")
    context = _question_text(body.get("context"), "context")
    options = body.get("options")
    if not isinstance(options, list) or not 2 <= len(options) <= 4:
        raise invalid("options must contain 2 to 4 choices")
    choices = []
    for option in options:
        if not isinstance(option, Mapping) or type(option.get("suggested", False)) is not bool:
            raise invalid("each option must be an object with an optional boolean suggested")
        choices.append((_question_text(option.get("label"), "option.label"),
                        _question_text(option.get("effect"), "option.effect"),
                        option.get("suggested", False)))
    if sum(choice[2] for choice in choices) > 1:
        raise invalid("at most one option may be suggested")
    blocks = body.get("blocks")
    if not isinstance(blocks, Mapping) or set(blocks) - {"mission_id", "idea_id"}:
        raise invalid("blocks must name a mission_id or idea_id")
    targets = {}
    for key, kind in (("mission_id", "Mission"), ("idea_id", "Idea")):
        identity = blocks.get(key)
        if identity is None:
            continue
        node = graph.get(identity) if isinstance(identity, str) else None
        if node is None or node.type != kind:
            raise invalid(f"blocks.{key} must name an existing {kind}")
        targets[key] = node
    if not targets:
        raise invalid("blocks must name an existing Mission or Idea")
    return title, context, choices, targets


def raise_question(service, body: object, *, actor: str) -> dict:
    """Record and notify one owner question, offering fixed, inert option ids."""
    graph = service.graph
    title, context, choices, targets = _question_body(graph, body)
    # Keep each supported option list explicit for the Decision kind inventory.
    options = (["option_1", "option_2"] if len(choices) == 2 else
               ["option_1", "option_2", "option_3"] if len(choices) == 3 else
               ["option_1", "option_2", "option_3", "option_4"])
    idea = targets.get("idea_id")
    with graph.transaction() as tx:
        decision = tx.put_node("Decision", {
            "kind": "owner_question", "title": title, "question": context,
            "options": options,
            "option_labels": {key: choice[0] for key, choice in zip(options, choices)},
            "option_effects": {key: choice[1] for key, choice in zip(options, choices)},
            "default": next((key for key, choice in zip(options, choices) if choice[2]), None),
            "idea_id": idea.id if idea else None,
            "why_now": "An owner answer is needed for the linked work.",
            "consequence_if_ignored": "The linked work keeps waiting for an owner answer.",
        }, {"creator": actor})
        for target in targets.values():
            tx.put_edge(decision.id, target.id, "decides")
    if service.notifier is not None:
        service.notifier.notify(decision)
    return {"decision_id": decision.id, "options": options}


def answer_refusal(kind: object, channel: str | None,
                   writable: bool) -> dict | None:
    """Why this viewer's answer route would refuse a question of ``kind``,
    as ``{code, reason, answer_at}``, or None when it would accept it.

    ``channel`` is what the viewer's answer route records (browser, native
    or nothing) and ``writable`` whether that route admits its writes. A
    planning question has no ``kind`` and needs only write access.
    """
    answer_at = (ANSWER_AT_BROWSER if kind == GOAL_RATIFICATION_KIND
                 else ANSWER_AT_OWNER_CHANNEL if kind in OWNER_ONLY_DECISION_KINDS
                 else ANSWER_AT_WRITER)
    if not writable:
        return {"code": REFUSAL_READ_ONLY, "answer_at": answer_at,
                "reason": "This viewer can read questions but not answer them."}
    if kind in OWNER_ONLY_DECISION_KINDS and channel not in brain_delegation.OWNER_CHANNELS:
        return {"code": REFUSAL_OWNER_CHANNEL, "answer_at": answer_at,
                "reason": "Only the owner can answer this, from their browser "
                          "or a device they marked."}
    if kind == GOAL_RATIFICATION_KIND and channel != brain_delegation.OWNER_CHANNEL:
        return {"code": REFUSAL_BROWSER_ONLY, "answer_at": answer_at,
                "reason": "Only the owner can ratify a goal, and only from "
                          "their browser."}
    return None


def listing(service, *, channel: str | None, writable: bool,
            limit: int = QUESTION_LIMIT) -> dict:
    """``{questions, total, truncated}`` over every open owner question,
    each stamped with whether this viewer may answer it."""
    from .storage.read_batch import batch
    with batch(service.graph):
        items = [*decision_items(service), *planning_items(service)]
    items.sort(key=_order_key)
    shown = [_stamp(item, channel, writable) for item in items[:limit]]
    return {"questions": shown, "total": len(items),
            "truncated": len(items) > limit}


def _stamp(item: dict, channel: str | None, writable: bool) -> dict:
    refusal = answer_refusal(item.pop("decision_kind", None), channel, writable)
    return {**item, "can_answer": refusal is None,
            "can_answer_reason": refusal and refusal["reason"],
            "answer_at": refusal and refusal["answer_at"]}


def _order_key(item: Mapping[str, Any]) -> tuple:
    return (TIER_ORDER.index(item["tier"]), str(item["created_at"] or ""),
            str(item["id"]))


def decision_items(service) -> list[dict]:
    """One ``choice`` item per open Decision card."""
    graph = service.graph
    items = []
    for card in service.open_decisions():
        node = graph.require(str(card["decision_id"]))
        options = [str(option) for option in card.get("options") or []]
        labels = card.get("option_labels") or {}
        effects = card.get("option_effects") or {}
        items.append({
            "id": node.id,
            "kind": KIND_CHOICE,
            "tier": attention.notification_tier_for_decision(node),
            "title": card.get("title") or card.get("question") or "Decision",
            "question": card.get("question"),
            "why_now": card.get("why_now") or card.get("rationale"),
            "blocks": _decision_blocks(graph, node, card),
            "options": [{"id": option, "label": str(labels.get(option) or option),
                         "effect": effects.get(option)} for option in options],
            "suggested": card.get("default"),
            "consequence_if_ignored": card.get("consequence_if_ignored"),
            "created_at": card.get("created_at") or node.created_at,
            "decision_id": node.id,
            "mission_id": card.get("mission_id"),
            "decision_kind": node.payload.get("kind"),
        })
    return items


def _decision_blocks(graph, node, card: Mapping[str, Any]) -> list[dict]:
    """The Build, project and Idea this card holds up, as present."""
    mission_id = card.get("mission_id")
    mission = graph.get(str(mission_id)) if mission_id else None
    blocks, idea = [], None
    if node.payload.get("kind") == "owner_question" and node.payload.get("idea_id"):
        idea = graph.get(node.payload["idea_id"])
    if mission is not None:
        contract = mission_contract(mission.payload)
        blocks.append(node_ref(mission.id, "Build", contract.goal))
        project = _project_ref(contract.repository.root, contract.repository.slug)
        if project is not None:
            blocks.append(project)
        if idea is None:
            idea = resolve_origin_idea(graph, mission)
    if idea is None:
        idea_id = node.payload.get("idea_id")
        bound = graph.get(str(idea_id)) if idea_id else None
        idea = bound if bound is not None and bound.type == "Idea" else None
    if idea is not None:
        blocks.append(_idea_ref(graph, idea))
    return blocks


def planning_items(service) -> list[dict]:
    """One ``text`` item per planning conversation, with no mission, whose
    latest turn is a planner question batch still waiting on an answer."""
    graph = service.graph
    items = []
    for view in service.open_conversations():
        head = graph.get(str(view["conversation_id"]))
        batch = _waiting_batch(graph, head)
        if batch is None:
            continue
        idea = resolve_conversation_idea(graph, head)
        # A retired Idea's question needs no answer; without this check a
        # conversation that never proposed a Mission stays open forever
        # (2026-11-08: four planner questions from August).
        if idea is not None and brain_delegation._retired_family_head(graph, idea) is not None:
            continue
        blocks = []
        if idea is not None:
            project = _project_ref(idea.payload.get("repository_root"))
            if project is not None:
                blocks.append(project)
            blocks.append(_idea_ref(graph, idea))
        items.append({
            "id": head.id,
            "kind": KIND_TEXT,
            "tier": attention.TIER_NEEDS_YOU,
            "title": consumer_title(str(view.get("idea") or ""),
                                    fallback="Planning question"),
            "question": batch,
            "why_now": PLANNING_WHY_NOW,
            "blocks": blocks,
            "options": [],
            "suggested": None,
            "consequence_if_ignored": PLANNING_CONSEQUENCE,
            "created_at": head.created_at,
            "conversation_id": head.id,
        })
    return items


def _waiting_batch(graph, head) -> str | None:
    """The open question batch when it is the conversation's latest turn."""
    if head is None:
        return None
    turns = head.payload.get("turns") or []
    last = turns[-1] if turns and isinstance(turns[-1], Mapping) else {}
    if last.get("role") != "oracle" or last.get("kind") != "message":
        return None
    return brain_delegation.open_question_batch(graph, head)


def _project_ref(root: object, slug: object = "") -> dict | None:
    shape = product_core.repository(root, slug)
    if not shape["slug"]:
        return None
    return {**node_ref(shape["slug"], "project", shape["slug"]),
            "root": shape["root"]}


def _idea_ref(graph, idea) -> dict:
    head = graph.head_of(idea.id)
    return node_ref(head.id, "Idea", consumer_title(
        str(head.payload.get("text") or ""), fallback="Idea"))
