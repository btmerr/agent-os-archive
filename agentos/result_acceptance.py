"""Explicit owner confirmation of one immutable Build result, without delivery effects."""

from .ids import content_digest, utc_now
from .mission import mission_digest


def view(mission, receipt, digest=None):
    certificate = receipt.get("completion_certificate") or {}
    binding = certificate.get("candidate_binding") or {}
    result_digest = content_digest({
        "mission_digest": digest or mission_digest(dict(mission.payload)),
        "run_id": certificate.get("run_id"), "candidate_binding": binding,
        "mission_state": certificate.get("mission_state"),
    })
    accepted = (receipt.get("claims", {}).get("owner_accepted", {}).get("status") == "confirmed")
    eligible = (certificate.get("mission_state") in {"MERGED", "ALREADY_SATISFIED"}
                and bool(binding.get("candidate_head"))
                and receipt.get("overall") != "superseded")
    return {"status": "confirmed" if accepted else "not_recorded",
            "eligible": eligible and not accepted, "result_digest": result_digest,
            "label": "Confirm I checked this result",
            "description": "Records your personal confirmation of this exact result. It does not merge or deploy changes."}


def accept(service, mission_id, *, actor, owner, result_digest):
    from .bundles import collect_mission_bundle
    from .outcome import outcome_receipt
    from .service import ServiceError

    if owner is not True:
        raise ServiceError("acceptance.owner_required", "Only an authenticated owner can confirm a result.")
    graph = service.graph
    # The native graph transaction takes the workspace write lock before reads.
    # Both the event and its edge commit together, including concurrent retries.
    with graph.lock, graph.transaction():
        mission = graph.require(mission_id)
        bundle = collect_mission_bundle(graph, mission_id)
        receipt = outcome_receipt(graph, bundle)
        current = view(mission, receipt)
        if result_digest != current["result_digest"]:
            raise ServiceError("acceptance.result_changed", "The result changed. Reload it before confirming.")
        existing = next((event for event in bundle.events
                         if event.payload.get("kind") == "outcome.accepted"
                         and event.payload.get("result_digest") == result_digest), None)
        if existing:
            return {"event_id": existing.id, "already_recorded": True}
        if not current["eligible"]:
            raise ServiceError("acceptance.ineligible", "Only a finished, current result can be confirmed.")
        certificate = receipt["completion_certificate"]
        event = graph.put_node("Event", {
            "kind": "outcome.accepted", "at": utc_now(), "actor": actor,
            "mission_id": mission_id, "mission_digest": mission_digest(dict(mission.payload)),
            "run_id": certificate.get("run_id"), "result_digest": result_digest,
            "binding": certificate["candidate_binding"], "owner_observed": True,
            "observer": "owner", "proof_type": "owner", "passed": True,
            "owner_observed_criteria": [row["criterion"] for row in certificate["criteria"]
                                        if row["required_proof_type"] == "owner"],
        }, {"creator": actor})
        graph.put_edge(mission_id, event.id, "produced")
        return {"event_id": event.id, "already_recorded": False}


def post(request, service, parsed, match):
    from .server import _post_ctx, _owner_actor
    ctx = _post_ctx(request)
    agent = parsed.path.startswith("/api/agent/")
    principal = getattr(ctx, "principal", None)
    owner = getattr(principal, "owner", False) if agent else getattr(request, "_native_browser_owner", True)
    result = accept(service, match.group(1), actor=ctx.actor if agent else _owner_actor(request),
                    owner=owner, result_digest=ctx.body.get("result_digest"))
    if agent:
        ctx.result = result
    else:
        request._send_json(result)


def dispatch_command(request, service, match):
    """Existing mission command dispatch, including owner-only acceptance."""
    from .server import _post_ctx
    from .storage.failed_pipeline import route as retry_pipeline
    ctx = _post_ctx(request)
    mission_id, command = match.groups()
    ctx.result = {
        "run": lambda: service.start_run(mission_id=mission_id),
        "cancel": lambda: service.cancel(mission_id, superseded_by=ctx.body.get("superseded_by"),
                                          reason=ctx.body.get("reason")),
        "retry-run": lambda: service.retry_run(mission_id),
        "retry-pipeline": lambda: retry_pipeline(service, mission_id),
        "retry-delivery": lambda: service.retry_delivery(mission_id),
        "accept-result": lambda: accept(service, mission_id, actor=ctx.actor,
            owner=getattr(ctx.principal, "owner", False), result_digest=ctx.body.get("result_digest")),
    }[command]()
