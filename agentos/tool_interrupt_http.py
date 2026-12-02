"""Authenticated list, stream and answer surfaces for the shared tool interrupt state machine."""

from __future__ import annotations

import json
import time

from . import review_surface, tool_interrupts
from .storage.node_reads import iter_select

#: Refusals that name a malformed command rather than a state conflict.
_MALFORMED = frozenset(f"review_surface.{reason}" for reason in (
    "invalid_keys", "invalid_type", "unknown_protocol", "unknown_action", "invalid_actor"))


def listing(graph, run_id=None) -> dict:
    """Return at most 1000 unexpired open calls, newest held call first.

    A ``run_id`` narrows the held candidates before the cap applies.
    """
    moment = time.time()
    calls = []
    scope = None if run_id is None else {"run": run_id}
    for event in iter_select(graph, "Event", payload=scope, kinds=("tool_interrupt.held",)):
        current = tool_interrupts.state(graph, event.payload["interrupt_id"])
        if current["status"] in tool_interrupts.OPEN and moment <= current["expires_at"]:
            calls.append({**{key: current[key] for key in (
                "interrupt_id", "operation", "arguments", "digest", "status", "expires_at")},
                "review_surface": review_surface.project_a2ui(graph, current["interrupt_id"])})
            if len(calls) == 1000:
                break
    return {"tool_interrupts": calls}


def stream(graph, run_id) -> bytes:
    """Frame each listed call's project_ag_ui() events as one finite SSE body."""
    frames = []
    for call in listing(graph, run_id)["tool_interrupts"]:
        for event in review_surface.project_ag_ui(graph, call["interrupt_id"]):
            frames.append(f"data: {json.dumps(event, separators=(',', ':'))}\n\n")
    return "".join(frames).encode()


def http_get(request, service, _parsed, _match) -> None:
    request._send_json(listing(service.graph), status=200)


def http_stream(request, service, _parsed, match) -> None:
    request._send_blob(stream(service.graph, match.group(1)),
                       "text/event-stream; charset=utf-8", cache="no-store")


def _session(request, parsed):
    """Return (agent, actor, owner) from the authenticated session, never the body."""
    from .server import _owner_actor, _post_ctx

    ctx = _post_ctx(request)
    agent = parsed.path.startswith("/api/agent/")
    actor = ctx.actor if agent else _owner_actor(request)
    owner = (getattr(ctx.principal, "owner", False) if agent
             else getattr(request, "_native_browser_owner", True))
    return ctx, agent, actor, owner


def _reply(request, ctx, agent, result, status) -> None:
    if agent:
        ctx.result, ctx.result_status = result, status
    else:
        request._send_json(result, status=status)


def http_post(request, service, parsed, match) -> None:
    """Answer as the authenticated owner; caller-supplied actor fields are ignored."""
    ctx, agent, actor, owner = _session(request, parsed)
    body = ctx.body
    try:
        if owner is not True:
            raise tool_interrupts.InterruptError("tool_interrupt.owner_required")
        answer_id = body.get("answer_id")
        if not isinstance(answer_id, str) or not answer_id.strip():
            raise tool_interrupts.InterruptError("tool_interrupt.answer_id_required")
        if body.get("choice") == "edit" and not isinstance(body.get("arguments", {}), dict):
            raise tool_interrupts.InterruptError("tool_interrupt.arguments_invalid")
        result = tool_interrupts.answer(
            service.graph, match.group(1), answer_id=answer_id, choice=body.get("choice"),
            actor=actor, digest=body.get("digest"),
            message=body.get("message"), arguments=body.get("arguments"))
        status = 409 if result.get("refused") else 200
        if result.get("refused"):
            result = {**result, "error": result["refused"], "detail": result["refused"]}
    except tool_interrupts.InterruptError as exc:
        code = str(exc).split(":", 1)[0]
        status = {"tool_interrupt.owner_required": 403, "tool_interrupt.unknown": 404}.get(code, 400)
        result = {"error": code, "detail": str(exc)}
    _reply(request, ctx, agent, result, status)


def http_submit(request, service, parsed, match) -> None:
    """Record one offered review message through review_surface.submit as the session owner.

    The body is the button's message. The URL must name the same interrupt;
    an echoed actor is ignored. Recording an answer never executes the call.
    """
    ctx, agent, actor, owner = _session(request, parsed)
    message = ctx.body
    if owner is not True:
        code, status, result = "tool_interrupt.owner_required", 403, {}
    elif type(message) is dict and type(message.get("interrupt_id")) is str \
            and message["interrupt_id"] != match.group(1):
        code, status, result = "tool_interrupt.interrupt_mismatch", 400, {}
    else:
        result = review_surface.submit(service.graph, message, actor=actor)
        code = result.get("refused")
        status = (200 if code is None else 400 if code in _MALFORMED
                  else 404 if code == "review_surface.unknown_interrupt" else 409)
    if code is not None:
        result = {**result, "error": code, "detail": code}
    _reply(request, ctx, agent, result, status)
