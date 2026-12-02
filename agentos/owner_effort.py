"""Active minutes the owner spent on one Mission, recorded by category.

``record`` appends one Event of kind ``owner.effort`` with a ``derived_from``
edge to the Mission: whole minutes from 1 to 600, one of six categories, the
authenticated actor and an optional note. A bad value or an unknown Mission
is a named refusal (``OwnerEffortError``) that records nothing. ``read``
returns the entries, minutes per category and the total. A Mission with no
entries reads ``status: "unrecorded"`` with ``total_minutes: null``, never 0:
minutes are only what the owner entered, never estimated from approval or
transition timestamps. Entries are append-only; nothing edits or deletes one.

The Agent API (``/api/agent/v1/missions/<id>/owner-effort``), the cockpit API
(``/api/v1/missions/<id>/owner-effort``) and ``agentos effort record|show``
share these two functions, so every surface reads the same entries and totals.

Escaped defects use separate ``mission.escaped_defect`` Events and Agent API
handlers. Only a Mission with canonical MERGED state and a merge Receipt for
its current Run can receive a defect; effort recording remains independent.
"""

from __future__ import annotations

import json
import os
import re

from .ids import utc_now

KIND = "owner.effort"
CATEGORIES = ("planning", "review", "approval", "steering", "recovery", "other")
MAX_MINUTES = 600
NOTE_LIMIT = 2000
ESCAPED_DEFECT_KIND = "mission.escaped_defect"
DESCRIPTION_LIMIT = 2000
FALSE_BLOCK_KIND = "mission.false_block"
EXPLANATION_LIMIT = 2000


class OwnerEffortError(Exception):
    def __init__(self, code: str, detail: str, status: int = 400) -> None:
        super().__init__(f"{code}: {detail}")
        self.code, self.detail, self.status = code, detail, status

    def payload(self) -> dict:
        return {"error": self.code, "detail": self.detail}


def _minutes(value) -> int:
    if value is None:
        raise OwnerEffortError("owner_effort.minutes_required", "minutes is required")
    if isinstance(value, bool) or not isinstance(value, int):
        raise OwnerEffortError("owner_effort.minutes_not_integer",
                               f"minutes must be a whole number, not {value!r}")
    if not 1 <= value <= MAX_MINUTES:
        raise OwnerEffortError("owner_effort.minutes_out_of_range",
                               f"minutes must be from 1 to {MAX_MINUTES}, not {value}")
    return value


def _category(value) -> str:
    if value is None:
        raise OwnerEffortError("owner_effort.category_required", "category is required")
    if value not in CATEGORIES:
        raise OwnerEffortError("owner_effort.category_unknown",
                               f"category must be one of {', '.join(CATEGORIES)}, not {value!r}")
    return value


def _note(value) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > NOTE_LIMIT:
        raise OwnerEffortError("owner_effort.note_invalid",
                               f"note must be text of at most {NOTE_LIMIT} characters")
    return value.strip() or None


def _require_mission(graph, mission_id) -> None:
    node = graph.get(mission_id) if isinstance(mission_id, str) and mission_id else None
    if node is None or node.type != "Mission":
        raise OwnerEffortError("owner_effort.mission_not_found", f"no Mission {mission_id!r}", 404)


def _entry(node) -> dict:
    payload = node.payload
    return {"id": node.id, "at": payload.get("at"), "actor": payload.get("actor"),
            "minutes": payload.get("minutes"), "category": payload.get("category"),
            "note": payload.get("note")}


def record(graph, mission_id, *, minutes, category, actor: str, note=None) -> dict:
    """Append one entry; return it with the Mission's entries and totals."""
    fields = {"minutes": _minutes(minutes), "category": _category(category), "note": _note(note)}
    # The Event and its edge commit together or not at all.
    with graph.lock, graph.transaction():
        _require_mission(graph, mission_id)
        event = graph.put_node("Event", {"kind": KIND, "at": utc_now(), "actor": actor,
                                         "mission_id": mission_id, **fields}, {"creator": actor})
        graph.put_edge(event.id, mission_id, "derived_from")
    return {"recorded": _entry(event), **read(graph, mission_id)}


def read(graph, mission_id) -> dict:
    """Entries oldest first, minutes per category and the total; unrecorded reads null."""
    _require_mission(graph, mission_id)
    entries = sorted((_entry(node) for _edge, node in
                      graph.neighbors(mission_id, edge_type="derived_from", direction="in")
                      if node.type == "Event" and node.payload.get("kind") == KIND),
                     key=lambda entry: entry["id"])
    by_category = {category: None for category in CATEGORIES}
    for entry in entries:
        by_category[entry["category"]] = (by_category[entry["category"]] or 0) + entry["minutes"]
    return {"mission_id": mission_id, "status": "recorded" if entries else "unrecorded",
            "entries": entries, "minutes_by_category": by_category,
            "total_minutes": sum(entry["minutes"] for entry in entries) if entries else None}


def http_get(request, service, _parsed, match) -> None:
    try:
        result, status = read(service.graph, match.group(1)), 200
    except OwnerEffortError as exc:
        result, status = exc.payload(), exc.status
    request._send_json(result, status=status)


def http_post(request, service, parsed, match) -> None:
    """Agent API (owner-marked principal) and cockpit (signed-in owner) recording."""
    from .server import _owner_actor, _post_ctx
    ctx = _post_ctx(request)
    agent = parsed.path.startswith("/api/agent/")
    owner = (getattr(ctx.principal, "owner", False) if agent
             else getattr(request, "_native_browser_owner", True))
    body = ctx.body
    try:
        if owner is not True:
            raise OwnerEffortError("owner_effort.owner_required", "only the owner records owner effort", 403)
        result, status = record(service.graph, match.group(1), minutes=body.get("minutes"),
                                category=body.get("category"), note=body.get("note"),
                                actor=ctx.actor if agent else _owner_actor(request)), 200
    except OwnerEffortError as exc:
        result, status = exc.payload(), exc.status
    if agent:
        ctx.result, ctx.result_status = result, status
    else:
        request._send_json(result, status=status)


class EscapedDefectError(OwnerEffortError):
    """Named escaped-defect refusal; a refusal records nothing."""


def _defect_mission(graph, mission_id) -> None:
    node = graph.get(mission_id) if isinstance(mission_id, str) and mission_id else None
    if node is None or node.type != "Mission":
        raise EscapedDefectError("escaped_defect.mission_not_found", f"no Mission {mission_id!r}", 404)


def _require_merge(graph, mission_id) -> None:
    from .projections import canonical_mission_rows
    rows = canonical_mission_rows(graph, mission_id=mission_id)
    row = rows[0] if rows else {}
    run_id = row.get("run_id")
    runs = {node.id for _, node in graph.neighbors(
        mission_id, edge_type="executed_as", direction="out") if node.type == "Run"}
    receipts = graph.receipts_for_runs([run_id]) if run_id in runs else []
    if row.get("state") != "MERGED" or not any(
        node.payload.get("effect") == "merge" and node.payload.get("run") == run_id
        and node.provenance.get("creator") == "agentos"
        and isinstance(node.payload.get("sha"), str) and node.payload["sha"].strip()
        for node in receipts
    ):
        raise EscapedDefectError("escaped_defect.merge_required",
                                 "Mission must be MERGED with a merge Receipt for its current Run", 409)


def _defect_entry(node) -> dict:
    return {"id": node.id, **{key: node.payload.get(key)
                             for key in ("at", "actor", "description")}}


def record_escaped_defect(graph, mission_id, *, description, actor: str) -> dict:
    """Atomically append one defect and its introducing Mission link."""
    if (not isinstance(description, str) or not description.strip()
            or len(description) > DESCRIPTION_LIMIT):
        raise EscapedDefectError("escaped_defect.description_invalid",
                                 f"description must be non-empty text of at most {DESCRIPTION_LIMIT} characters")
    with graph.lock, graph.transaction():
        _defect_mission(graph, mission_id)
        _require_merge(graph, mission_id)
        event = graph.put_node("Event", {
            "kind": ESCAPED_DEFECT_KIND, "mission_id": mission_id,
            "description": description.strip(), "actor": actor, "at": utc_now(),
        }, {"creator": actor})
        graph.put_edge(event.id, mission_id, "derived_from")
    return {"recorded": _defect_entry(event), **read_escaped_defects(graph, mission_id)}


def read_escaped_defects(graph, mission_id) -> dict:
    """Read recorded defects, including for a Mission subsequently superseded."""
    _defect_mission(graph, mission_id)
    entries = sorted((_defect_entry(node) for _, node in graph.neighbors(
        mission_id, edge_type="derived_from", direction="in")
        if node.type == "Event" and node.payload.get("kind") == ESCAPED_DEFECT_KIND),
        key=lambda entry: entry["id"])
    return {"mission_id": mission_id, "entries": entries, "count": len(entries)}


def escaped_defect_summary(graph, accepted_mission_ids) -> dict:
    """Count recorded defects over the scoreboard's existing accepted cohort."""
    accepted = len(accepted_mission_ids)
    count = sum(read_escaped_defects(graph, mission_id)["count"]
                for mission_id in accepted_mission_ids)
    return {"recorded_defects": count, "accepted_outcomes": accepted,
            "defects_per_accepted_outcome": count / accepted if accepted else None}


def http_get_escaped_defects(request, service, _parsed, match) -> None:
    try:
        result, status = read_escaped_defects(service.graph, match.group(1)), 200
    except EscapedDefectError as exc:
        result, status = exc.payload(), exc.status
    request._send_json(result, status=status)


def http_post_escaped_defect(request, service, _parsed, match) -> None:
    from .server import _post_ctx
    ctx = _post_ctx(request)
    try:
        if getattr(ctx.principal, "owner", False) is not True:
            raise EscapedDefectError("escaped_defect.owner_required", "only the owner records escaped defects", 403)
        ctx.result = record_escaped_defect(service.graph, match.group(1),
            description=ctx.body.get("description"), actor=ctx.actor)
    except EscapedDefectError as exc:
        ctx.result, ctx.result_status = exc.payload(), exc.status


class FalseBlockError(OwnerEffortError):
    """An invalid owner judgment records nothing."""


def _false_block_mission(graph, mission_id) -> None:
    node = graph.get(mission_id) if isinstance(mission_id, str) and mission_id else None
    if node is None or node.type != "Mission":
        raise FalseBlockError("false_block.mission_not_found", f"no Mission {mission_id!r}", 404)


def _require_refusal(graph, mission_id, source, refusal_id) -> None:
    from .bundles import is_binding_review
    artifact = graph.get(refusal_id) if isinstance(refusal_id, str) and refusal_id else None
    if artifact is None:
        raise FalseBlockError("false_block.refusal_not_found", "refusal_id must identify an artifact", 404)
    runs = [node for _, node in graph.neighbors(
        mission_id, edge_type="executed_as", direction="out") if node.type == "Run"]
    if source == "review":
        valid = (artifact.type == "Review" and artifact.payload.get("approve") is False
                 and is_binding_review(artifact.payload)
                 and any(node.id == refusal_id for run in runs for _, node in graph.neighbors(
                     run.id, edge_type="reviewed_by", direction="out")))
    else:
        payload = artifact.payload
        prs = {node.id for run in runs if run.id == payload.get("run")
               for _, node in graph.neighbors(run.id, edge_type="delivered_as", direction="out")
               if node.type == "PullRequest"}
        valid = (artifact.type == "Receipt" and payload.get("effect") == "prospective_merge_gate"
                 and isinstance(payload.get("disposition"), str)
                 and bool(payload["disposition"].strip()) and payload["disposition"] != "green"
                 and any(node.id in prs for _, node in graph.neighbors(
                     refusal_id, edge_type="receipt_of", direction="out")))
    if not valid:
        raise FalseBlockError("false_block.refusal_invalid",
                              "artifact must record a linked gate or binding review refusal for this Mission", 409)


def _false_block_entry(node) -> dict:
    return {"id": node.id, **{key: node.payload.get(key) for key in (
        "mission_id", "source", "refusal_id", "explanation", "actor", "at")}}


def read_false_blocks(graph, mission_id) -> dict:
    """Read owner judgments oldest first, counting each Mission/refusal pair once."""
    _false_block_mission(graph, mission_id)
    entries = {}
    for _, node in sorted(graph.neighbors(mission_id, edge_type="derived_from", direction="in"),
                          key=lambda pair: pair[1].id):
        if node.type == "Event" and node.payload.get("kind") == FALSE_BLOCK_KIND:
            entries.setdefault(node.payload["refusal_id"], _false_block_entry(node))
    return {"mission_id": mission_id, "entries": list(entries.values()), "count": len(entries)}


def record_false_block(graph, mission_id, *, source, refusal_id, explanation, actor: str) -> dict:
    """Append a judgment and both evidence links atomically; retries reuse the first judgment."""
    from .storage.project_graph import ProjectGraph
    from .storage.graph import BoundReads
    if source not in ("gate", "review"):
        raise FalseBlockError("false_block.source_invalid", "source must be gate or review")
    if (not isinstance(explanation, str) or not explanation.strip()
            or len(explanation) > EXPLANATION_LIMIT):
        raise FalseBlockError("false_block.explanation_invalid",
                              f"explanation must be non-empty text of at most {EXPLANATION_LIMIT} characters")
    with graph.lock, graph.transaction() as tx:
        reads = graph
        if isinstance(graph, ProjectGraph):
            # Serialize the check and append across native workers, before reading entries.
            tx._heads()
            reads = BoundReads(tx)
        _false_block_mission(reads, mission_id)
        _require_refusal(reads, mission_id, source, refusal_id)
        result = read_false_blocks(reads, mission_id)
        recorded = next((entry for entry in result["entries"] if entry["refusal_id"] == refusal_id), None)
        if recorded is None:
            event = tx.put_node("Event", {
                "kind": FALSE_BLOCK_KIND, "mission_id": mission_id, "source": source,
                "refusal_id": refusal_id, "explanation": explanation.strip(), "actor": actor, "at": utc_now(),
            }, {"creator": actor})
            tx.put_edge(event.id, mission_id, "derived_from")
            tx.put_edge(event.id, refusal_id, "derived_from")
            recorded = _false_block_entry(event)
            result = read_false_blocks(reads, mission_id)
    return {"recorded": recorded, **result}


def false_block_summary(graph, scored_mission_ids) -> dict:
    """Recorded refusals per Mission in the scoreboard totals, merged or otherwise."""
    count = sum(read_false_blocks(graph, mission_id)["count"] for mission_id in scored_mission_ids)
    denominator = len(scored_mission_ids)
    return {"recorded_false_blocks": count, "scored_missions": denominator,
            "false_blocks_per_scored_mission": count / denominator if denominator else None,
            "basis": "owner_recorded"}


def http_get_false_blocks(request, service, _parsed, match) -> None:
    try:
        result, status = read_false_blocks(service.graph, match.group(1)), 200
    except FalseBlockError as exc:
        result, status = exc.payload(), exc.status
    request._send_json(result, status=status)


def http_post_false_block(request, service, _parsed, match) -> None:
    from .server import _post_ctx
    ctx = _post_ctx(request)
    try:
        if getattr(ctx.principal, "owner", False) is not True:
            raise FalseBlockError("false_block.owner_required", "only the owner records false blocks", 403)
        ctx.result = record_false_block(service.graph, match.group(1), source=ctx.body.get("source"),
            refusal_id=ctx.body.get("refusal_id"), explanation=ctx.body.get("explanation"), actor=ctx.actor)
    except FalseBlockError as exc:
        ctx.result, ctx.result_status = exc.payload(), exc.status


def add_cli(sub):
    effort = sub.add_parser("effort", help="record or show the owner's active minutes on a mission")
    actions = effort.add_subparsers(dest="effort_action", required=True)
    recorded = actions.add_parser("record", help="record whole minutes of owner effort on one mission")
    recorded.add_argument("mission_id")
    recorded.add_argument("--minutes", help=f"whole minutes, 1 to {MAX_MINUTES}")
    recorded.add_argument("--category", help="one of " + ", ".join(CATEGORIES))
    recorded.add_argument("--note", default=None, help="optional note")
    shown = actions.add_parser("show", help="a mission's effort entries, minutes per category and total")
    shown.add_argument("mission_id")


def cli(args, *, graph_opener, out=None):
    import sys
    out = out or sys.stdout
    graph = graph_opener()
    try:
        if args.effort_action == "record":
            # Whole-number text becomes an int; anything else reaches record() and is refused.
            minutes = (int(args.minutes) if isinstance(args.minutes, str)
                       and re.fullmatch(r"[+-]?\d+", args.minutes.strip()) else args.minutes)
            result = record(graph, args.mission_id, minutes=minutes, category=args.category,
                            note=args.note, actor=os.environ.get("USER") or "owner")
        else:
            result = read(graph, args.mission_id)
    except OwnerEffortError as exc:
        print(json.dumps(exc.payload(), indent=2), file=out)
        return 1
    print(json.dumps(result, indent=2), file=out)
    return 0
