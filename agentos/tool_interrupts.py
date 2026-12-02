"""Durable tool interrupts with localized recovery (roadmap E09, first slice).

A consequential tool call that needs a person is held as an interrupt. Its
history is append-only Event nodes (kind ``tool_interrupt.*``), so a
disconnect, a restart or a second device sees the same held operation. One
state machine serves every tool:

    held --message--> held
    held --approve(digest)--> approved --execute--> executing --> executed
    approved --pause--> paused --resume(digest)--> approved
    held | paused --edit--> superseded, plus a new held interrupt for the revised
                   arguments: a new digest, so it needs its own approval
    held | approved | paused --reject--> rejected;  --cancel--> cancelled
    held | approved | paused past its expiry --> expired (recorded on the next answer)
    executing --(the call raised)--> in_doubt --reconcile--> executed | not_applied
    executed --compensate--> compensating --> compensated (declared undo only)
    compensating --(undo raised)--> compensation_in_doubt
    compensating | compensation_in_doubt --reconcile--> compensated | executed

Every answer carries an answer id. The same id again returns the recorded
outcome and changes nothing (a duplicated mobile answer); another answer to a
settled interrupt is refused. ``execute`` records its intent before calling
the tool and never calls it twice: an intent without a result reads as
``executing`` or ``in_doubt`` until ``reconcile`` records what was observed.
``cancel_run`` says what completed, what it cancelled, which completed
effects cannot be undone, which were compensated, and which are in doubt.
Compensation records its intent before undo and never attempts undo twice.

Not in this slice: routing a provider's own adapters through ``hold`` (each
is certified separately, E06), and surfacing interrupts on the web and phone.
"""

from __future__ import annotations

import time

from .ids import content_digest, ulid, utc_now

KIND = "tool_interrupt"
OPEN = ("held", "approved", "paused")
STATUSES = ("held", "message", "approved", "paused", "rejected", "cancelled", "expired", "superseded", "executing",
            "in_doubt", "executed", "not_applied", "compensating", "compensation_in_doubt", "compensated")
#: The indexed kind column narrows every read to interrupt events.
KINDS = tuple(f"{KIND}.{status}" for status in STATUSES)
CHOICES = ("approve", "reject", "cancel", "message", "edit", "pause", "resume")
_ALLOWED = {
    "approve": (("held",), "tool_interrupt.not_held"),
    "message": (("held",), "tool_interrupt.not_held"),
    "edit": (("held", "paused"), "tool_interrupt.not_held"),
    "reject": (OPEN, "tool_interrupt.not_open"),
    "cancel": (OPEN, "tool_interrupt.not_open"),
    "pause": (("approved",), "tool_interrupt.not_approved"),
    "resume": (("paused",), "tool_interrupt.not_open"),
}


class InterruptError(ValueError):
    pass


def _events(graph, interrupt_id):
    from .storage.node_reads import iter_select
    return list(iter_select(graph, "Event", payload={"interrupt_id": interrupt_id}, kinds=KINDS,
                            newest_first=False, insertion_order=True))


def _put(tx, interrupt_id, status, **fields):
    return tx.put_node("Event", {"kind": f"{KIND}.{status}", "at": utc_now(), "interrupt_id": interrupt_id,
                                 "status": status, **fields}, {"creator": "agentos-tool-interrupts"})


def _fold(events) -> dict:
    if not events or events[0].payload["status"] != "held":
        raise InterruptError("tool_interrupt.unknown")
    state = {**events[0].payload, "messages": [], "answers": {}}
    for event in events[1:]:
        payload = event.payload
        if payload.get("answer_id"):
            state["answers"][payload["answer_id"]] = payload["status"]
        if payload["status"] == "message":
            state["messages"].append(payload["message"])
            continue
        state["status"] = payload["status"]
        for key in ("result", "observation", "successor", "actor", "error"):
            if key in payload:
                state[key] = payload[key]
    state.pop("kind", None)
    return state


def state(graph, interrupt_id) -> dict:
    return _fold(_events(graph, interrupt_id))


def hold(graph, *, run_id, operation, arguments, ttl_seconds=86400, compensation=None,
         supersedes=None, now=None) -> dict:
    """Hold one consequential call for a person; ``compensation`` names its undo, if any."""
    from .effect_gateway import OPERATIONS
    if operation not in {row.id for row in OPERATIONS}:
        raise InterruptError(f"tool_interrupt.operation_not_inventoried:{operation}")
    interrupt_id = ulid()
    moment = time.time() if now is None else now
    with graph.transaction() as tx:
        _put(tx, interrupt_id, "held", run=run_id, operation=operation, arguments=dict(arguments),
             digest=content_digest({"operation": operation, "arguments": dict(arguments)}),
             expires_at=moment + ttl_seconds, compensation=compensation, supersedes=supersedes)
    return state(graph, interrupt_id)


def answer(graph, interrupt_id, *, answer_id, choice, actor, digest=None, message=None,
           arguments=None, now=None) -> dict:
    if choice not in CHOICES:
        raise InterruptError(f"tool_interrupt.choice_unknown:{choice}")
    moment = time.time() if now is None else now
    with graph.transaction() as tx:
        current = _fold(_events(graph, interrupt_id))
        if answer_id in current["answers"]:
            return {**current, "replayed": True}
        if current["status"] in OPEN and moment > current["expires_at"]:
            _put(tx, interrupt_id, "expired", answer_id=answer_id, actor=actor)
            return {**current, "status": "expired", "refused": "tool_interrupt.expired"}
        allowed, refusal = _ALLOWED[choice]
        if current["status"] not in allowed:
            return {**current, "refused": refusal}
        if choice in ("approve", "resume") and digest != current["digest"]:
            return {**current, "refused": "tool_interrupt.digest_mismatch"}
        if choice == "message":
            _put(tx, interrupt_id, "message", answer_id=answer_id, actor=actor, message=str(message or ""))
        elif choice == "edit":
            successor = ulid()
            revised = dict(arguments or {})
            _put(tx, successor, "held", run=current["run"], operation=current["operation"], arguments=revised,
                 digest=content_digest({"operation": current["operation"], "arguments": revised}),
                 expires_at=current["expires_at"], compensation=current["compensation"], supersedes=interrupt_id)
            _put(tx, interrupt_id, "superseded", answer_id=answer_id, actor=actor, successor=successor)
        else:
            status = {"approve": "approved", "reject": "rejected", "cancel": "cancelled",
                      "pause": "paused", "resume": "approved"}[choice]
            _put(tx, interrupt_id, status, answer_id=answer_id, actor=actor)
    return state(graph, interrupt_id)


def execute(graph, interrupt_id, perform, *, now=None) -> dict:
    """Call ``perform(arguments)`` once for an approved, unexpired interrupt."""
    moment = time.time() if now is None else now
    with graph.transaction() as tx:
        current = _fold(_events(graph, interrupt_id))
        if current["status"] != "approved":
            return {**current, "refused": f"tool_interrupt.not_approved:{current['status']}"}
        if moment > current["expires_at"]:
            _put(tx, interrupt_id, "expired")
            return {**current, "status": "expired", "refused": "tool_interrupt.expired"}
        _put(tx, interrupt_id, "executing")
    try:
        result = perform(dict(current["arguments"]))
    except Exception as exc:  # the effect may have happened; observe, never repeat
        with graph.transaction() as tx:
            _put(tx, interrupt_id, "in_doubt", error=f"{type(exc).__name__}: {exc}"[:300])
        return state(graph, interrupt_id)
    with graph.transaction() as tx:
        _put(tx, interrupt_id, "executed", result=result if isinstance(result, dict) else {"value": str(result)})
    return state(graph, interrupt_id)


def reconcile(graph, interrupt_id, *, happened: bool, observation) -> dict:
    with graph.transaction() as tx:
        current = _fold(_events(graph, interrupt_id))
        if current["status"] not in ("executing", "in_doubt", "compensating", "compensation_in_doubt"):
            return {**current, "refused": "tool_interrupt.nothing_in_doubt"}
        status = ("compensated" if happened else "executed") if current["status"] in (
            "compensating", "compensation_in_doubt") else ("executed" if happened else "not_applied")
        _put(tx, interrupt_id, status, observation=dict(observation))
    return state(graph, interrupt_id)


def compensate(graph, interrupt_id, undo) -> dict:
    with graph.transaction() as tx:
        events = _events(graph, interrupt_id)
        current = _fold(events)
        attempted = any(event.payload["status"] == "compensating" for event in events)
        if current["status"] != "executed" or not current["compensation"] or attempted:
            return {**current, "refused": "tool_interrupt.not_compensable"}
        _put(tx, interrupt_id, "compensating")
    try:
        result = undo(dict(current["arguments"]), dict(current.get("result") or {}))
    except Exception as exc:  # undo may have happened; observe, never repeat
        with graph.transaction() as tx:
            _put(tx, interrupt_id, "compensation_in_doubt", error=f"{type(exc).__name__}: {exc}"[:300])
        return state(graph, interrupt_id)
    with graph.transaction() as tx:
        _put(tx, interrupt_id, "compensated", result=result if isinstance(result, dict) else {"value": str(result)})
    return state(graph, interrupt_id)


def cancel_run(graph, run_id, *, answer_id, actor, now=None) -> dict:
    """Cancel every open interrupt of a run and say what already happened."""
    from .storage.node_reads import iter_select
    held = iter_select(graph, "Event", payload={"run": run_id}, kinds=(f"{KIND}.held",))
    report = {"run": run_id, "completed": [], "cancelled": [], "irreversible": [], "in_doubt": [],
              "compensated": [], "compensation_in_doubt": [], "other": []}
    for event in held:
        interrupt_id = event.payload["interrupt_id"]
        current = state(graph, interrupt_id)
        if current["status"] in OPEN:
            current = answer(graph, interrupt_id, answer_id=f"{answer_id}:{interrupt_id}", choice="cancel",
                             actor=actor, now=now)
        bucket = {"cancelled": "cancelled", "executed": "completed", "executing": "in_doubt",
                  "in_doubt": "in_doubt", "compensated": "compensated",
                  "compensating": "compensation_in_doubt",
                  "compensation_in_doubt": "compensation_in_doubt"}.get(current["status"], "other")
        row = {"interrupt_id": interrupt_id, "operation": current["operation"], "status": current["status"]}
        report[bucket].append(row)
        if current["status"] == "executed" and (not current["compensation"] or any(
                event.payload["status"] == "compensating" for event in _events(graph, interrupt_id))):
            report["irreversible"].append(row)
    return report
