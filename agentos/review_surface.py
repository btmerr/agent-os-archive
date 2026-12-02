"""Host-bound review payloads for AG-UI and A2UI clients.

These local payload contracts are not full protocol implementations. Clients
return a button's message; only the host can turn it into an interrupt answer.
No projection or submission executes the held operation.
"""

from __future__ import annotations

from contextlib import nullcontext
from copy import deepcopy
import time
from types import MappingProxyType
from typing import NamedTuple

from . import tool_interrupts
from .ids import content_digest
from .storage.node_reads import iter_select


class Component(NamedTuple):
    id: str
    type: str
    role: str
    accessible_label: str
    meaning: str


CATALOG = (
    Component("details", "text", "status", "Tool interrupt details",
              "Display the held operation and its review state."),
    Component("arguments", "argument_list", "list", "Tool arguments",
              "Display the exact arguments covered by the approval digest."),
    Component("approve", "button", "button", "Approve tool call",
              "Approve the displayed operation and arguments."),
    Component("reject", "button", "button", "Reject tool call",
              "Reject the held tool call."),
    Component("cancel", "button", "button", "Cancel tool call",
              "Cancel the held tool call."),
)
ACTIONS = MappingProxyType({"approve": "approve", "reject": "reject", "cancel": "cancel"})
_PROTOCOLS = ("agentos.review.ag-ui.v1", "agentos.review.a2ui.v1")
_KEYS = frozenset(("protocol", "interrupt_id", "action_id", "binding_token"))
_KEY_SETS = tuple(_KEYS | extra for extra in (
    frozenset(), frozenset(("actor",)), frozenset(("digest",)), frozenset(("actor", "digest"))))


def _events(graph, interrupt_id):
    # Count the complete history, including messages that leave status unchanged.
    return list(iter_select(graph, "Event", payload={"interrupt_id": interrupt_id},
                            kinds=tool_interrupts.KINDS, newest_first=False, insertion_order=True))


def _binding(current, event_count):
    return content_digest({"interrupt_id": current["interrupt_id"], "digest": current["digest"],
                           "status": current["status"], "event_count": event_count})


def _actions(current):
    return {"held": list(ACTIONS), "approved": ["reject", "cancel"],
            "paused": ["reject", "cancel"]}.get(current["status"], [])


def _current(graph, interrupt_id, moment):
    events = _events(graph, interrupt_id)
    current = tool_interrupts._fold(events)
    if current["status"] in tool_interrupts.OPEN and moment > current["expires_at"]:
        current["status"] = "expired"
    return current, len(events)


def _review(graph, interrupt_id):
    current, count = _current(graph, interrupt_id, time.time())
    return {**{key: deepcopy(current[key]) for key in (
        "interrupt_id", "operation", "arguments", "digest", "expires_at", "status")},
        "binding_token": _binding(current, count), "actions": _actions(current)}


def _components(review, protocol):
    components = []
    for spec in CATALOG:
        if spec.type == "button" and spec.id not in review["actions"]:
            continue
        component = dict(spec._asdict())
        if spec.type == "button":
            component["message"] = {"protocol": protocol, "interrupt_id": review["interrupt_id"],
                                    "action_id": spec.id, "binding_token": review["binding_token"]}
        elif spec.type == "argument_list":
            component["value"] = deepcopy(review["arguments"])
        else:
            component["value"] = {key: deepcopy(value) for key, value in review.items()
                                  if key not in ("arguments", "actions")}
        components.append(component)
    return components


def project_ag_ui(graph, interrupt_id):
    """Return a finite event sequence; a held call ends the run as an interrupt."""
    review = _review(graph, interrupt_id)
    return [
        {"type": "RUN_STARTED", "protocol": _PROTOCOLS[0], "interrupt_id": interrupt_id},
        {"type": "CUSTOM", "name": "agentos.review", "value": {
            **review, "components": _components(review, _PROTOCOLS[0])}},
        {"type": "RUN_FINISHED", "outcome": "interrupt", "interrupt_id": interrupt_id},
    ]


def project_a2ui(graph, interrupt_id):
    """Return a separate surface whose components all come from CATALOG."""
    review = _review(graph, interrupt_id)
    return {"protocol": _PROTOCOLS[1], "surface_id": interrupt_id, **review,
            "components": _components(review, _PROTOCOLS[1])}


class _AnswerGraph:
    """Let answer join the host transaction."""

    def __init__(self, graph, transaction):
        self._graph, self._transaction = graph, transaction

    def __getattr__(self, name):
        return getattr(self._graph, name)

    def transaction(self):
        return nullcontext(self._transaction)


def _refused(reason):
    return {"refused": f"review_surface.{reason}"}


def submit(graph, message, *, actor, now=None):
    """Validate one button message and record at most one host-derived answer.

    The four required string fields are the button's complete command. Optional
    string actor/digest echoes are accepted but ignored; every other key is
    refused. Authentication of the caller's actor belongs to the host.
    Refusals, including replay and elapsed expiry, never append an Event.
    """
    if type(message) is not dict or frozenset(message) not in _KEY_SETS:
        return _refused("invalid_keys")
    if any(type(value) is not str for value in message.values()):
        return _refused("invalid_type")
    if message["protocol"] not in _PROTOCOLS:
        return _refused("unknown_protocol")
    if message["action_id"] not in ACTIONS:
        return _refused("unknown_action")
    if type(actor) is not str or not actor:
        return _refused("invalid_actor")
    # The writer reservation spans validation and answer, so another connection
    # cannot insert an answer or edit between the binding check and the append.
    with graph.transaction() as tx:
        moment = time.time() if now is None else now
        try:
            current, count = _current(graph, message["interrupt_id"], moment)
        except tool_interrupts.InterruptError:
            return _refused("unknown_interrupt")
        answer_id = content_digest({"kind": "review_surface.answer", "interrupt_id": message["interrupt_id"],
                                    "binding_token": message["binding_token"], "action_id": message["action_id"]})
        if answer_id in current["answers"]:
            return {**_refused("replay"), "replayed": True}
        if current["status"] == "expired":
            return _refused("expired")
        if message["binding_token"] != _binding(current, count):
            return _refused("binding_mismatch")
        if message["action_id"] not in _actions(current):
            return _refused("action_not_offered")
        tool_interrupts.answer(_AnswerGraph(graph, tx), current["interrupt_id"], answer_id=answer_id,
                               choice=ACTIONS[message["action_id"]], actor=actor, digest=current["digest"], now=moment)
        # Read the full history even when it exceeds answer's bounded return view.
        return tool_interrupts._fold(_events(graph, current["interrupt_id"]))
