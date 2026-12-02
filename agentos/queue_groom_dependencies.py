"""Queue grooming for Ideas whose Dependencies point at work retired without landing.

Such an Idea can never plan (the Operator skips it every pass with
plan_dependency_unmet); 21 of 60 autopilot targets were stuck this way on
2026-10-13. The groom retires the depending Idea with the entry and the
dependency's own retirement reason named, under the same ``queue.auto_groom``
policy as the other retirements. A dependency whose reason cites delivery, or
names a re-queued successor that is still alive, is not dead. The reason
deliberately does not carry the owner-confirmed groom prefix, which
``brain_delegation`` reads as landing evidence.
"""


def retire_dependency_dead(service, summary) -> None:
    from . import brain_delegation, groom_evidence
    from .idea_requirements import remaining
    try:
        # The evidence groomer's head query: it tolerates a forked lifecycle,
        # which the queue projection refuses (idea.lifecycle_conflict) until
        # the forked-head groom later in the same sweep resolves it.
        heads = groom_evidence.queued_heads(service.graph)
    except Exception as exc:
        service._queue_groom_degraded(summary, "load", exc)
        return
    for head in heads:
        try:
            idea = service.graph.get(head.id)
            dead = brain_delegation.dead_dependencies(service.graph, idea) if idea is not None else []
            if not dead:
                continue
            if remaining(idea.payload):
                # An Idea with open requirements is held for a person, never dropped.
                summary.setdefault("held", []).append({
                    "idea_id": idea.id, "reason": "dependency_dead",
                    "entries": sorted({str(item["entry"]) for item in dead})})
                continue
            reasons = {str(item["entry"]): item.get("retired_reason") or "none recorded" for item in dead}
            entries = sorted(reasons)
            cited = "; ".join(f'{entry} was retired with reason "{reasons[entry]}"' for entry in entries)
            reason = (f"{brain_delegation._DEPENDENCY_DEAD_PREFIX}: {', '.join(entries)}; {cited}; "
                      "re-queue the dependency or drop the Dependencies entry")
            service.retire_idea(idea.id, reason, actor="agentos-groom")
            summary["retired"].append({"idea_id": idea.id, "reason": "dependency_dead", "entries": entries})
        except Exception as exc:
            service._queue_groom_degraded(summary, "finding", exc)
