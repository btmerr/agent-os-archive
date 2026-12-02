"""A read-only handoff summary so a second operator can take over.

After a disconnect the next operator needs four answers from retained
evidence, not from a transcript: what happened (the newest Decision Answers
and settled tool calls), what is held (open Decisions and open tool calls,
each with its answer route), what is in doubt (tool calls whose effect was
attempted without a recorded result) and what to do next. Building the
summary only reads the graph; it never answers, reconciles or retries.
"""

from __future__ import annotations

import time

from . import projections, tool_interrupts
from .approval_binding import BINDING_FIELD
from .storage.node_reads import iter_select

#: Every list keeps at most this many entries beside its total.
LIMIT = 50
#: Statuses whose effect was attempted without an observed result.
IN_DOUBT = ("executing", "in_doubt", "compensating", "compensation_in_doubt")
#: A Build state that retires its still-unanswered approval card.
_RETIRED = ("MERGED", "CANCELLED", "DRAFT_READY", "FAILED")


def _bounded(rows) -> dict:
    rows = list(rows)
    return {"items": rows[:LIMIT], "total": len(rows), "truncated": len(rows) > LIMIT}


def _routes(path: str) -> dict:
    return {"method": "POST", "agent": "/api/agent/v1" + path, "browser": "/api/v1" + path}


def _answers(graph) -> dict:
    rows, total = [], 0
    for answer in graph.iter_type("Answer"):
        total += 1
        if len(rows) == LIMIT:
            continue
        decision = next((node for _, node in graph.neighbors(answer.id, edge_type="answers")
                         if node.type == "Decision"), None)
        rows.append({"decision_id": decision.id if decision else None,
                     "title": decision.payload.get("title") if decision else None,
                     "choice": answer.payload.get("choice"),
                     "approver": answer.payload.get("approver") or answer.provenance.get("creator"),
                     "channel": answer.provenance.get("channel"), "at": answer.created_at})
    return {"items": rows, "total": total, "truncated": total > LIMIT}


def _retired(graph, decision) -> bool:
    if "approve" not in decision.payload["options"]:
        return False
    mission = next((node for _, node in graph.neighbors(decision.id, edge_type="decides")
                    if node.type == "Mission"), None)
    rows = projections.canonical_mission_rows(
        graph, mission_id=mission.id, tolerate_missing=True) if mission else []
    return bool(rows) and rows[0]["state"] in _RETIRED


def _open_decisions(graph) -> list[dict]:
    rows = []
    for decision in graph.iter_type("Decision", newest_first=False):
        options = decision.payload.get("options")
        if (decision.payload.get("kind") == "ceiling_amendment" or not isinstance(options, list)
                or not any(isinstance(option, str) and option.strip() for option in options)
                or graph.neighbors(decision.id, edge_type="answers", direction="in")
                or _retired(graph, decision)):
            continue
        binding = decision.payload.get(BINDING_FIELD)
        rows.append({"decision_id": decision.id, "title": decision.payload.get("title"),
                     "kind": decision.payload.get("kind"), "options": options,
                     "created_at": decision.created_at,
                     "expires_at": binding.get("expires_at") if isinstance(binding, dict) else None,
                     "answer_route": _routes(f"/decisions/{decision.id}/answer")})
    return rows


def _tool_calls(graph, moment) -> tuple[list, list, list]:
    settled, held, doubted = [], [], []
    for event in iter_select(graph, "Event", kinds=("tool_interrupt.held",)):
        current = tool_interrupts.state(graph, event.payload["interrupt_id"])
        status = current["status"]
        row = {"interrupt_id": current["interrupt_id"], "operation": current["operation"],
               "run": current.get("run"), "status": status}
        if status in IN_DOUBT:
            doubted.append({**row, "error": current.get("error")})
        elif status in tool_interrupts.OPEN and moment <= current["expires_at"]:
            held.append({**row, "digest": current["digest"], "expires_at": current["expires_at"],
                         "answer_route": _routes(f"/tool-interrupts/{current['interrupt_id']}/answer")})
        else:
            settled.append({**row, "status": "expired" if status in tool_interrupts.OPEN else status,
                            "actor": current.get("actor"), "error": current.get("error")})
    return settled, held, doubted


def _next_action(doubted: list, decisions: list, held_calls: list) -> dict:
    if doubted:
        call = doubted[0]
        return {"kind": "reconcile_tool_call", "interrupt_id": call["interrupt_id"],
                "operation": call["operation"], "route": None,
                "summary": f"Observe whether {call['operation']} took effect, then record it with "
                           "tool_interrupts.reconcile; never repeat the call."}
    if decisions:
        decision = decisions[0]
        return {"kind": "answer_decision", "decision_id": decision["decision_id"],
                "title": decision["title"], "route": decision["answer_route"],
                "summary": f"Answer the oldest held Decision: {decision['title'] or decision['decision_id']}."}
    summary = ("Open tool calls remain. Review held.tool_calls for their current status and answer routes."
               if held_calls else "Nothing is waiting.")
    return {"kind": "none", "route": None, "summary": summary}


def summary(service) -> dict:
    """What happened, what is held, what is in doubt and the next action."""
    graph = service.graph
    settled, held_calls, doubted = _tool_calls(graph, time.time())
    decisions = _open_decisions(graph)
    return {
        "schema": "agentos.handoff.v1",
        "happened": {"answers": _answers(graph), "tool_calls": _bounded(settled)},
        "held": {"decisions": _bounded(decisions), "tool_calls": _bounded(held_calls)},
        "in_doubt": {"tool_calls": _bounded(doubted)},
        "next_action": _next_action(doubted, decisions, held_calls),
    }


def http_get(request, service, _parsed, _match) -> None:
    request._send_json(summary(service), status=200)
