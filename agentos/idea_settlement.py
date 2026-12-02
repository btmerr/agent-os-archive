"""Idea settlement for terminal missions, lifted out of MissionService.

The mission that delivered failed-Idea settlement (01M2NPZ8AVTT04Y9MR8N9C2VT7,
2026-09-16) grew agentos/service.py past its line ceiling once composed onto
a main that had grown concurrently; the settlement logic lives here and the
service keeps one-line delegations."""
from __future__ import annotations

import traceback

from . import idea_requirements, intent_trace
from .idea_queue import recovery_evidence_exhausted
from .storage import node_reads


def queue_follow_up(service, mission_id: str) -> dict | None:
    """Queue one proposal piece after merge, atomically and at most once."""
    try:
        row = service._mission_row(mission_id)
        if row is None or row["state"] != "MERGED":
            return None
        graph = service.graph
        if idea_requirements.ledger(graph.require(mission_id).payload)[0]:
            # Open requirements keep the origin Idea queued; no follow-up Idea.
            return None
        with graph.transaction():
            idea = intent_trace.resolve_origin_idea(graph, graph.require(mission_id))
            if idea is None:
                return None
            root, _, _ = service.idea_queue.lifecycle(idea.id)
            kind = "idea.follow_up_queued"
            previous = node_reads.select(
                graph, "Event", payload={"kind": kind, "queued_idea": root.id}, limit=1)
            if previous:
                chain = previous[0].payload
                origin_id, index = chain["origin_idea"], chain["index"] + 1
                follow_ups = chain["follow_ups"][:5]
            else:
                proposers = [node for _, node in graph.neighbors(
                    mission_id, edge_type="proposes", direction="in")
                    if node.type == "Conversation"]
                conversation = max(proposers, key=lambda node: node.id, default=None)
                follow_ups = conversation.payload.get("follow_ups") if conversation else None
                if not isinstance(follow_ups, list):
                    return None
                origin_id, index, follow_ups = root.id, 0, follow_ups[:5]
            if not 0 <= index < len(follow_ups):
                return None
            if node_reads.select(graph, "Event", payload={
                    "kind": kind, "origin_idea": origin_id, "index": index}, limit=1):
                return None
            text = follow_ups[index]["text"].strip()
            later = follow_ups[index + 1:]
            if later:
                text += "\n\nAlready scheduled follow-ups:\n" + "\n".join(
                    "- " + piece["text"].strip() for piece in later)
            origin = graph.require(origin_id)
            queued = service.idea_queue.queue(
                text, origin.payload["repository_root"], "agentos",
                tags=["follow-up", origin_id])
            graph.put_edge(queued["id"], origin_id, "derived_from")
            graph.put_node("Event", {
                "kind": kind, "origin_idea": origin_id, "index": index,
                "queued_idea": queued["id"], "merged_mission": mission_id,
                "follow_ups": follow_ups,
            }, {"creator": "agentos"})
            return queued
    except Exception:
        # Follow-up scheduling must never disrupt a committed merge.
        return None


def requeue_open_requirements(service, mission, idea) -> dict | None:
    """Keep the origin Idea queued while requirements it recorded are open.

    Returns None when the Mission carries no requirements or delivered the
    last open one, so the caller retires the Idea as before."""
    _, head, ids = service.idea_queue.lifecycle(idea.id)
    # Every merged or already-satisfied Mission of the family counts, so a
    # close-out skipped earlier is recovered by the next one.
    earlier = [service.graph.get(identity) for identity, state in
               service.idea_queue._family_mission_states(ids, allow_branches=True).items()
               if state in ("MERGED", "ALREADY_SATISFIED") and identity != mission.id]
    covered = sorted({item for node in earlier if node is not None
                      for item in node.payload.get("covers") or ()})
    recorded = {**dict(head.payload), "delivered_requirements": sorted(
        set(head.payload.get("delivered_requirements") or ()) | set(covered))}
    payload = dict(mission.payload)
    if not idea_requirements.ledger(payload)[0] and idea_requirements.ledger(head.payload)[0]:
        # A Mission planned without requirements delivers none of the recorded ones.
        payload = {**payload, "requirements": head.payload["requirements"], "covers": []}
    state = idea_requirements.close_out_state(payload, recorded)
    if state is None:
        return None
    from .storage.ideas import requeue_delivered
    record = requeue_delivered(service.graph, idea.id, mission.id, state)
    if not state["open"]:
        # The final ledger and the retirement are one revision.
        service._close_project(idea.id)
        return {"retired": True, "idea_id": idea.id, "retired_id": record["id"],
                "duplicate": bool(record.get("duplicate"))}
    service._event(mission.id, "workflow.origin_idea_requeued", {
        "idea_id": idea.id, "requeued_id": record["id"], "duplicate": bool(record.get("duplicate")),
        "delivered": state["delivered"], "open": state["open"]})
    return {"retired": False, "requeued": True, "idea_id": idea.id,
            "requeued_id": record["id"], "open": state["open"]}


def recovery_exhausted(service, mission_id: str) -> bool:
    """Reobserve recovery policy inside the Idea writer transaction."""
    row = service._maybe_mission_row(mission_id)
    if row is None or row["state"] not in {"FAILED", "CANCELLED"}:
        return False
    action, _ = service._recovery_disposition(mission_id, row=row)
    if action is not None:
        return False
    eligibility = service._recovery_eligibility(mission_id, row=row)
    if (eligibility.recommended_action is not None
            or "eligible" in (eligibility.retry_run, eligibility.retry_pipeline, eligibility.retry_delivery)
            or "inspection is unavailable" in eligibility.reason):
        return False
    return recovery_evidence_exhausted(
        service.graph, mission_id, row, lambda identity: service.registry.get(identity))

def settle_terminal_idea(service, mission_id: str, *, row: dict | None = None) -> dict | None:
    try:
        row = row if row is not None else service._mission_row(mission_id)
        if row is None or row["state"] not in ("FAILED", "CANCELLED"):
            return None
        options = dict(expected_state=row["state"], blocked_reason=row.get("blocked_reason"))
        from .storage.ideas import settle_terminal_mission
        settled = settle_terminal_mission(service.graph, mission_id, **options)
    except Exception:
        # A lifecycle repair must not disrupt the terminal transition.
        return None
    try:
        # Whether or not this Mission settled its Idea: a cancelled re-plan
        # with a planning reply still open settles nothing, and the merge it
        # outlived stayed unrecorded (E20 R2, 2026-11-08).
        _recover_merged_close_out(service, mission_id)
    except Exception:
        traceback.print_exc()
    return settled


def _recover_merged_close_out(service, mission_id: str) -> dict | None:
    """Run the close-out a merged sibling skipped while this Mission was active.

    A merge records the requirements it covered, but its close-out is skipped
    (idea.mission_active) while another Mission of the same Idea is active, such
    as a re-issue planned just before the merge landed. When that Mission ends
    without merging, nothing recorded the merge: the requirement stayed open and
    the Idea was planned again (three merges on 2026-11-07).
    """
    mission = service.graph.get(mission_id)
    idea = intent_trace.resolve_origin_idea(service.graph, mission) if mission is not None else None
    if idea is None:
        return None
    _, head, ids = service.idea_queue.lifecycle(idea.id)
    if head.payload.get("status") not in ("planning", "queued"):
        # Retired and project heads record nothing; the startup walk over every
        # historical terminal Mission stops here for almost all of them.
        return None
    recorded = set(head.payload.get("delivered_requirements") or ())
    for identity, state in sorted(service.idea_queue._family_mission_states(
            ids, allow_branches=True).items()):
        merged = service.graph.get(identity) if state == "MERGED" else None
        if merged is not None and set(merged.payload.get("covers") or ()) - recorded:
            return service._retire_origin_idea(
                identity, f"close-out recovered after {mission_id} ended", terminal_state="MERGED")
    return None

def recover_stranded_close_outs(service, heads=None) -> list[dict]:
    """Hourly: run the close-out an ended Build skipped, from each Idea left in planning.

    The recovery above starts from the sibling that ended. It never ran when
    that sibling's own settlement raised, when the sibling was one of the
    terminal Missions past the startup walk's 1,000-row page, or when the Idea
    recorded no requirements, so a merged Build has no covers to compare. Six
    merged Builds left their Ideas claimed in planning on 2026-11-10. Starting
    from the stranded head needs none of those to hold.
    """
    if heads is None:
        from .storage.queued_planning import _planning_heads
        heads = _planning_heads(service.graph)
    queue, recovered = service.idea_queue, []
    for head in heads:
        _, current, ids = queue.lifecycle(head.id)
        if current.payload.get("status") != "planning":
            continue
        states = queue._family_mission_states(ids, allow_branches=True)
        if queue.has_live_family_mission(ids, allow_branches=True):
            # A live Build still holds the Idea; its own ending settles it.
            continue
        if "MERGED" not in states.values():
            # Every Build ended without merging and its settlement never ran (an
            # Idea for another repository from 2026-09-28 stayed claimed for six weeks). The
            # ordinary rule for an ended Build decides, newest Build first.
            for identity in sorted((identity for identity, state in states.items()
                                    if state in ("FAILED", "CANCELLED")), reverse=True):
                settled = settle_terminal_idea(service, identity)
                if settled:
                    recovered.append({"idea": current.id, "mission": identity, **settled})
                    break
            continue
        ledgered = bool(idea_requirements.ledger(current.payload)[0])
        recorded = set(current.payload.get("delivered_requirements") or ())
        for identity in sorted(identity for identity, state in states.items() if state == "MERGED"):
            merged = service.graph.get(identity)
            if merged is None:
                continue
            if ledgered and not set(merged.payload.get("covers") or ()) - recorded:
                continue
            if not ledgered:
                # Without a ledger the merge itself closes the Idea, but only its own Idea.
                origin = intent_trace.resolve_origin_idea(service.graph, merged)
                if origin is None or queue.lifecycle(origin.id)[1].id != current.id:
                    continue
            result = service._retire_origin_idea(
                identity, "close-out recovered from the Idea left in planning", terminal_state="MERGED")
            if result and (result.get("retired") or result.get("requeued")):
                recovered.append({"idea": current.id, "mission": identity, **result})
            break
    return recovered


def reconcile_idea_settlements(service) -> list[dict]:
    """Startup: settle each FAILED/CANCELLED mission of an Idea still queued
    or planning, through the same guarded, idempotent operation the terminal
    transition itself uses.

    Only a planning head settles and only a planning or queued head records a
    close-out, so the walk starts from those few heads. It once started from
    the newest 1,000 terminal missions and resolved each one's Idea twice:
    about 20 minutes of graph walks after every core restart (2026-11-26),
    nearly all for Ideas long retired. Each family offers only its newest
    failed or cancelled mission, the one whose ending settles the Idea as it
    happens; trying every one re-walked the family per mission, still over
    12 minutes after a restart for families with long failure histories.
    """
    graph = service.graph
    if not hasattr(graph, "database"):
        missions = [str(row["mission_id"]) for row in graph.mission_rows(
            states=("FAILED", "CANCELLED"), limit=1000)]
    else:
        from .backlog_closers import open_heads
        queue, missions = service.idea_queue, []
        for head in open_heads(graph):
            _, _, ids = queue.lifecycle(head["id"])
            states = queue._family_mission_states(ids, allow_branches=True)
            ended = [identity for identity, state in states.items() if state in ("FAILED", "CANCELLED")]
            missions += [max(ended)] if ended else []
    findings: list[dict] = []
    for mission_id in dict.fromkeys(missions):
        result = service._settle_terminal_idea(mission_id)
        if result:
            findings.append({"mission": mission_id, **result})
    return findings
