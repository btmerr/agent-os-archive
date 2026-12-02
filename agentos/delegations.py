"""Every current delegation the owner has given, in one read-only view.

A row names what one delegation lets Agent OS do without asking (``scope``),
when it ends (``expires_at``, null when it never does), how often it was used
(``uses``, with ``use_limit`` when it has one) and the existing owner route
that withdraws it (``revoke``). Only authority in force right now is listed:
a revoked or exhausted rule, an inactive or automerge-disabled merge grant,
the manual decision mode and a completed or superseded goal produce no row.

Learned trust (a repository/action-class ratification streak) grants nothing
on its own, so it is listed apart under ``learned_guidance`` with
``grants_authority`` false. Listing, recommendations and explanations only
read; they never create, consume or revoke a grant.

``prepare_recommendation`` turns one current recommendation into an ordinary
owner Decision bound to its id, repository, evidence and one exact change: a
tighter one withdraws the covering rule or Autopilot grant, a broader one is
the bounded remembered rule a pending ratification card already offers.
Preparing grants nothing. ``answer_recommendation`` is the Decision/Answer
path's handler: only the owner on an owner channel answers, a stale or
altered card is refused, and an accept applies the bound change through the
existing revoke and grant-consent helpers.

``explain_authority`` answers the same question for one Build: which merge
grant, owner answer, Autopilot grant, remembered rule, guarded path or hard
constraint allowed or held its merge and each Brain action taken on it, read
from the merge Receipt, the recorded lane, Reviews and action Events.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

from . import approval_binding, brain_autopilot, brain_delegation, brain_trust, decision_packet, workflow_profiles
from . import policy as policy_mod
from .bundles import collect_mission_bundle
from .errors import ServiceError
from .ids import content_digest
from .mission_contract import mission_contract
from .storage.node_reads import iter_select

KIND_AUTOPILOT = "autopilot_grant"
KIND_DECISION_MODE = "decision_mode"
KIND_MERGE_GRANT = "merge_grant"
KIND_RULE = "approve_and_remember_rule"
KIND_GOAL = "brain_goal"

GOAL_LIFECYCLE_KIND = "operator_brain.goal_lifecycle"
BRAIN_MESSAGE_ROUTE = "/api/v1/brain/message"
MERGE_DELEGATION_ROUTE = "/api/v1/settings/merge-delegation"
MERGE_DELEGATION_ID = "merge_delegation"
EXECUTED = frozenset({"success", "failure"})
RECOMMENDATION_JUDGMENT_WINDOW = 5
RECOMMENDATION_REJECTION_THRESHOLD = 2
RECOMMENDATION_KIND = "delegation.policy_recommendation"
RECOMMENDATION_ACTOR = "agentos"
ACCEPT = "accept"
CHANGE_REVOKE_RULE = "revoke_remembered_rule"
CHANGE_WITHDRAW_AUTOPILOT = "withdraw_autopilot_grant"
CHANGE_REMEMBER_RULE = "remember_bounded_rule"
STALE = "recommendation.stale"
ALTERED = "recommendation.altered"
OWNER_REQUIRED = "decision.owner_channel_required"

BASIS_MERGE_GRANT = "merge_grant"
BASIS_OWNER_ANSWER = "owner_answer"
BASIS_AUTOPILOT = "autopilot_grant"
BASIS_RULE = "approval_rule"
BASIS_GUARDED = "guarded_path"
BASIS_CONSTRAINT = "hard_constraint"
ALLOWED, HELD, PENDING = "allowed", "held", "pending"
MERGE_GRANTED_CHOICE = "merge_delegation_granted"
GUARDED_PATHS_KEY = "workflow.guarded_paths"


def _revoke(route: str, body: dict) -> dict:
    return {"method": "POST", "route": route, "body": body}


def _goal_revoke(status: str) -> dict:
    # /pause only moves an active goal; a paused goal still holding its
    # grants is ended by /complete, the other existing lifecycle command.
    command = "/pause" if status == "active" else "/complete"
    return _revoke(BRAIN_MESSAGE_ROUTE, {"message": command, "agent_role": "operator"})


def _row(kind: str, row_id: str, scope: dict, *, uses: int, revoke: dict,
         expires_at: str | None = None, use_limit: int | None = None) -> dict:
    row = {"kind": kind, "id": row_id, "scope": scope, "expires_at": expires_at,
           "uses": uses, "revoke": revoke}
    if use_limit is not None:
        row["use_limit"] = use_limit
    return row


def _goal_status(graph, goal, epoch: int) -> str:
    latest = next(iter(iter_select(graph, "Event", payload={
        "kind": GOAL_LIFECYCLE_KIND, "goal_id": goal.id, "brain_epoch": epoch,
        "agent_role": "operator"}, provenance={"creator": brain_trust.OPERATOR_ACTOR})), None)
    action = latest.payload.get("action") if latest is not None else None
    return {"pause": "paused", "complete": "completed"}.get(action, "active")


def current_goals(graph) -> list[tuple[object, str]]:
    """Each repository's newest unsuperseded Operator goal that is active or
    paused, paired with that status (the goal the Brain itself reads)."""
    from .brain import BRAIN_EPOCH
    seen_roots: set = set()
    goals = []
    for node in iter_select(graph, "Memory", provenance={"creator": brain_trust.OPERATOR_ACTOR},
                            tags=("standing-intent", f"brain-epoch-{BRAIN_EPOCH}")):
        root = (node.payload.get("scope") or {}).get("repo_root")
        if root in seen_roots or any(other.type == "Memory" for _, other in graph.neighbors(
                node.id, edge_type="supersedes", direction="in")):
            continue
        seen_roots.add(root)
        status = _goal_status(graph, node, BRAIN_EPOCH)
        if status != "completed":
            goals.append((node, status))
    return goals


def _action_uses(graph) -> dict:
    """Executed Brain actions counted per goal, per Autopilot grant Decision,
    and in total for those taken under a goal delegation."""
    uses = {"goal": {}, "grant": {}, "delegated": 0}
    for event in iter_select(graph, "Event", payload={"kind": brain_trust.ACTION_EVENT_KIND},
                             provenance={"creator": brain_trust.OPERATOR_ACTOR}):
        payload = event.payload
        if payload.get("status") not in EXECUTED:
            continue
        goal_id = payload.get("standing_intent_id")
        uses["goal"][goal_id] = uses["goal"].get(goal_id, 0) + 1
        binding = payload.get("goal_delegation")
        if payload.get("authorization_mode") == brain_delegation.AUTHORIZATION_MODE \
                and isinstance(binding, dict):
            decision_id = binding.get("decision_id")
            uses["grant"][decision_id] = uses["grant"].get(decision_id, 0) + 1
            uses["delegated"] += 1
    return uses


def _authorized_autopilot_grant(graph, goal):
    """The goal's newest answered repository-scope delegation card, when its
    answer authorized it (the card Brain's own grant status reads)."""
    for decision in iter_select(graph, "Decision", payload={
            "kind": brain_delegation.KIND, "goal_id": goal.id}):
        if decision.payload.get("scope_kind") not in brain_delegation.REPOSITORY_SCOPES:
            continue
        choice = brain_delegation.answer_choice(graph, decision)
        if choice is None or choice == brain_delegation.WITHDRAWN:
            continue
        return decision if choice == "authorize" else None
    return None


def autopilot_rows(graph, goals, uses) -> list[dict]:
    rows = []
    for goal, status in goals:
        decision = _authorized_autopilot_grant(graph, goal)
        if decision is None:
            continue
        payload = decision.payload
        rows.append(_row(KIND_AUTOPILOT, decision.id, {
            "goal_id": goal.id, "goal_status": status,
            "repo_root": payload.get("repo_root"),
            "repository_identity": payload.get("repository_identity"),
            "scope_kind": payload.get("scope_kind"),
            "action_classes": list(payload.get("action_classes") or []),
            "protected_paths": brain_delegation.protected_paths_granted(payload),
            "decision_mode": (brain_delegation.AUTONOMOUS if brain_delegation.autonomous_grant(payload)
                              else brain_delegation.SUPERVISED),
        }, uses=uses["grant"].get(decision.id, 0), revoke=_goal_revoke(status)))
    return rows


def decision_mode_rows(uses) -> list[dict]:
    mode = brain_delegation.decision_mode()
    if mode == brain_delegation.MANUAL:
        return []
    key = brain_delegation.DECISION_MODE_KEY
    return [_row(KIND_DECISION_MODE, key, {"policy_key": key, "mode": mode},
                 uses=uses["delegated"],
                 revoke=_revoke(f"/api/v1/policy/{key}", {"value": brain_delegation.MANUAL}))]


def merge_grant_rows(service) -> list[dict]:
    if not policy_mod.get_bool("github.automerge"):
        return []
    grant = service.merge_grants.current()
    if grant is None:
        return []
    attribution = service.merge_grants.attribution(grant)
    granted_at = str(grant.get("granted_at") or "")
    merges = sum(receipt.created_at >= granted_at for receipt in iter_select(
        service.graph, "Receipt", payload={"effect": "merge", "delegated_by": attribution}))
    return [_row(KIND_MERGE_GRANT, MERGE_DELEGATION_ID, {
        "label": grant.get("scope"), "repos": list(grant.get("repos") or []),
        "granted_by": grant.get("granted_by"), "granted_at": grant.get("granted_at"),
    }, uses=merges, revoke=_revoke(MERGE_DELEGATION_ROUTE, {"active": False}))]


def _rule_is_active(graph, grant) -> bool:
    # grant_active/ratification_grants can persist context invalidation.
    # Compose their read-only predicates here to keep GETs free of writes.
    if (not brain_trust._grant_consent_valid(graph, grant)
            or brain_trust._grant_invalidation_recorded(graph, grant)
            or brain_trust._grant_invalid_reason(graph, grant) is not None):
        return False
    records = brain_trust._grant_batch_consumption_records(graph, grant)
    if len({action for _, action in records}) != len(records) or any(
            brain_trust._grant_use_record(graph, grant, answer, action) is None
            for answer, action in records):
        return False
    granted = brain_trust._parse_time(grant.payload.get("granted_at"))
    expires = brain_trust._parse_time(grant.payload.get("expires_at"))
    limit = grant.payload.get("use_limit")
    return (granted is not None and expires is not None
            and granted <= brain_trust._grade_time(None) < expires
            and type(limit) is int and limit > 0
            and len(brain_trust._grant_batch_consumed_action_event_ids(graph, grant)) < limit)


def rule_rows(graph) -> list[dict]:
    rows = []
    for grant in iter_select(graph, "Decision", payload={"kind": brain_trust.RATIFICATION_GRANT_KIND}):
        if _rule_is_active(graph, grant):
            rows.append(_row(KIND_RULE, grant.id, dict(grant.payload.get("scope") or {}),
                uses=len(brain_trust._grant_batch_consumed_action_event_ids(graph, grant)),
                use_limit=grant.payload.get("use_limit"), expires_at=grant.payload.get("expires_at"),
                revoke=_revoke(f"/api/v1/brain/ratification-grants/{grant.id}/revoke", {})))
    return rows


def goal_rows(goals, uses) -> list[dict]:
    return [_row(KIND_GOAL, goal.id, {
        "repo_root": (goal.payload.get("scope") or {}).get("repo_root"),
        "statement": str(goal.payload.get("statement") or ""),
        "scope_kind": brain_autopilot.scope_kind(goal), "status": status,
    }, uses=uses["goal"].get(goal.id, 0), revoke=_goal_revoke(status)) for goal, status in goals]


def learned_guidance(graph) -> list[dict]:
    """Ratification streaks per repository and graduating action class; they
    inform the ask-first gate but are never authority by themselves."""
    keys = sorted({
        (str(node.payload.get("repository_identity")), str(node.payload.get("action_class")))
        for node in iter_select(graph, "Decision", payload={"kind": brain_trust.AUTHORIZATION_KIND})
        if node.payload.get("trust_band") == brain_trust.BAND_GRADUATING
        and node.payload.get("repository_identity") and node.payload.get("action_class")})
    return [{"repository_identity": repository, "action_class": action_class,
             **brain_trust.trust_snapshot(graph, repository, action_class),
             "grants_authority": False} for repository, action_class in keys]


def _current_rows(service) -> list[dict]:
    graph = service.graph
    goals = current_goals(graph)
    uses = _action_uses(graph)
    return [*autopilot_rows(graph, goals, uses), *decision_mode_rows(uses),
            *merge_grant_rows(service), *rule_rows(graph), *goal_rows(goals, uses)]


def _covers_class(row, repository: str, action_class: str) -> bool:
    scope = row["scope"]
    if scope.get("repository_identity") != repository:
        return False
    return (row["kind"] == KIND_RULE and scope.get("action_class") == action_class
            or row["kind"] == KIND_AUTOPILOT and action_class in scope.get("action_classes", []))


def _recommendation(direction, repository, action_class, row, evidence_ids, reason) -> dict:
    proposal = {"direction": direction, "repository_identity": repository,
        "action_class": action_class,
        "delegation": {"kind": row["kind"], "id": row["id"]} if row else None,
        "proposed_change": row["revoke"] if row else None,
        "evidence_ids": evidence_ids, "reason": reason,
        "state": "proposed", "grants_authority": False}
    return {"id": content_digest(proposal), **proposal}


def _recommendations(graph, rows) -> list[dict]:
    keys = set()
    for decision in iter_select(graph, "Decision", kinds=(brain_trust.AUTHORIZATION_KIND,
            brain_trust.RATIFICATION_KIND, brain_trust.GOAL_RATIFICATION_KIND),
            provenance={"creator": brain_trust.OPERATOR_ACTOR}):
        payload = decision.payload
        repository = payload.get("repository_identity")
        classes = ([payload["action_class"]] if payload.get("action_class")
                   else payload.get("action_classes") or [])
        if repository:
            keys.update((repository, action_class) for action_class in classes)
    proposals = []
    for repository, action_class in sorted(keys):
        judgments = brain_trust._qualifying_judgments(graph, repository, action_class)
        recent = [judgment for judgment in judgments if judgment[1] != "reverse"
                  or brain_trust.owner_authorization(graph.require(judgment[2]))
                  ][-RECOMMENDATION_JUDGMENT_WINDOW:]
        rejections = [evidence for _, kind, evidence in recent if kind == "reverse"]
        covering = [row for row in rows if _covers_class(row, repository, action_class)]
        if len(rejections) >= RECOMMENDATION_REJECTION_THRESHOLD:
            for row in covering:
                proposals.append(_recommendation("tighter", repository, action_class, row, rejections,
                    f"{len(rejections)} owner rejections in the last {RECOMMENDATION_JUDGMENT_WINDOW} "
                    "judgments; consider withdrawing this delegation."))
        elif not rejections and not any(row["kind"] == KIND_RULE for row in covering):
            snapshot = brain_trust.trust_snapshot(graph, repository, action_class,
                required_ratifications=policy_mod.get_int("brain.trust.required_ratifications"))
            if snapshot["graduated"]:
                proposals.append(_recommendation("broader", repository, action_class, None,
                    snapshot["ratification_ids"],
                    "Graduated with no recent owner rejection and no active remembered rule; "
                    "consider an approve-and-remember rule."))
    return proposals


def recommendations(service) -> list[dict]:
    """Suggest changes from recorded outcomes without granting or changing authority."""
    return _recommendations(service.graph, _current_rows(service))


def listing(service) -> dict:
    rows = _current_rows(service)
    return {
        "delegations": rows,
        "learned_guidance": learned_guidance(service.graph),
        "recommendations": _recommendations(service.graph, rows),
    }


def _current_recommendation(service, recommendation_id) -> dict | None:
    return next((item for item in recommendations(service) if item["id"] == recommendation_id), None)


def _open_offer(graph, card, repository: str, action_class: str) -> bool:
    """Whether an open ratification card's bounded grant offer for this
    exact key still matches freshly derived facts and live policy."""
    payload = card.payload
    offer = payload.get("grant_offer")
    if (card.type != "Decision" or payload.get("kind") != brain_trust.RATIFICATION_KIND
            or card.provenance.get("creator") != brain_trust.OPERATOR_ACTOR
            or (payload.get("repository_identity"), payload.get("action_class")) != (repository, action_class)
            or brain_trust._answers(graph, card) or not brain_trust._valid_grant_offer(offer)
            or brain_delegation.card_refusal(card) is not None):
        return False
    anchor = SimpleNamespace(id=payload.get("action_event_id"), payload={
        "scope": offer["scope"], "origin_action_event_id": payload.get("action_event_id")})
    return (offer["scope"]["authority_envelope"]["required_ratifications"]
            == policy_mod.get_int("brain.trust.required_ratifications")
            and brain_trust._grant_candidate_scope(graph, card) == offer["scope"]
            and not brain_trust._grant_disqualified_before(graph, anchor, None))


def _remember_change(card) -> dict:
    offer = card.payload["grant_offer"]
    return {"effect": CHANGE_REMEMBER_RULE, "origin_decision_id": card.id, "origin_decision_digest": card.digest,
            "action_event_id": card.payload.get("action_event_id"), "offer_digest": content_digest(offer), **offer}


def _resolved_change(graph, proposal) -> dict | None:
    """The one exact change accepting ``proposal`` applies, or None when no
    explicit bounded change exists for it now. A broader suggestion resolves
    only to the fixed one-hour, ten-use rule the newest open ratification
    card for its key offers."""
    delegation, repository, action_class = (
        proposal["delegation"], proposal["repository_identity"], proposal["action_class"])
    if proposal["direction"] == "tighter":
        effect = {KIND_RULE: CHANGE_REVOKE_RULE, KIND_AUTOPILOT: CHANGE_WITHDRAW_AUTOPILOT}.get(delegation["kind"])
        node = graph.get(delegation["id"])
        if effect is None or node is None:
            return None
        return {"effect": effect, "delegation_id": node.id, "delegation_digest": node.digest}
    card = next((card for card in iter_select(graph, "Decision", payload={
        "kind": brain_trust.RATIFICATION_KIND, "repository_identity": repository, "action_class": action_class},
        provenance={"creator": brain_trust.OPERATOR_ACTOR}) if _open_offer(graph, card, repository, action_class)),
        None)
    return _remember_change(card) if card is not None else None


def _change_current(graph, proposal, change) -> bool:
    """The bound change still applies: a tighter one to the same delegation,
    a broader one to the same still-open offering card."""
    if change.get("effect") != CHANGE_REMEMBER_RULE:
        return _resolved_change(graph, proposal) == change
    card = graph.get(str(change.get("origin_decision_id") or ""))
    return (card is not None and _open_offer(graph, card, proposal["repository_identity"], proposal["action_class"])
            and _remember_change(card) == change)


def _binding_digest(recommendation_id: str, change: dict) -> str:
    return approval_binding.action_digest({"recommendation_id": recommendation_id, "change": change})


def _question(proposal, change) -> str:
    key = f"{proposal['action_class']} in {proposal['repository_identity']}"
    if change["effect"] == CHANGE_REMEMBER_RULE:
        return (f"Remember a bounded rule for {key}? {proposal['reason']} Accepting answers ratification card "
                f"{change['origin_decision_id']} with Grant: it ratifies that card's action and ratifies up to "
                f"{change['use_limit']} matching actions within {change['expiry_seconds'] // 60} minutes. It "
                "authorizes no execution, approval, merge, renewal or wider scope. Bound scope: "
                + json.dumps(change["scope"], sort_keys=True))
    what = "remembered rule" if change["effect"] == CHANGE_REVOKE_RULE else "Autopilot grant"
    return (f"Withdraw the {what} {change['delegation_id']} covering {key}? {proposal['reason']} "
            "Accepting withdraws exactly that delegation; every other delegation stays as it is.")


def _option_effects(change) -> dict:
    accept = ("Ratifies the bound card's action and remembers future ratification within the offer's limits."
              if change["effect"] == CHANGE_REMEMBER_RULE else
              "Withdraws exactly the bound delegation now; the Brain asks you again for this action class.")
    return {ACCEPT: accept, "decline": "Records that you kept the current policy; no delegation or rule changes."}


def _open_decision(graph, proposal, change, actor):
    """Open, or return the still-answerable, owner card for one recommendation."""
    with graph.transaction() as transaction:
        for decision in iter_select(graph, "Decision", payload={
                "kind": RECOMMENDATION_KIND, "recommendation_id": proposal["id"]},
                provenance={"creator": RECOMMENDATION_ACTOR}):
            if (decision.payload.get("change") == change and not brain_trust._answers(graph, decision)
                    and brain_delegation.card_refusal(decision) is None):
                return decision, False
        decision = transaction.put_node("Decision", {
            "kind": RECOMMENDATION_KIND,
            "title": "Tighten a delegation" if proposal["direction"] == "tighter" else "Remember a bounded rule",
            "question": _question(proposal, change),
            "options": ["accept", "decline"],
            "option_labels": {ACCEPT: "Accept", "decline": "Keep current policy"},
            "option_effects": _option_effects(change),
            "consequence_if_ignored": "Nothing changes: every current delegation stays exactly as it is.",
            "recommendation_id": proposal["id"], "recommendation": proposal,
            "direction": proposal["direction"], "repository_identity": proposal["repository_identity"],
            "action_class": proposal["action_class"], "evidence_ids": list(proposal["evidence_ids"]),
            "change": change, "change_digest": content_digest(change), "prepared_by": actor,
            approval_binding.BINDING_FIELD: approval_binding.issue(_binding_digest(proposal["id"], change)),
        }, {"creator": RECOMMENDATION_ACTOR})
        bound = change.get("delegation_id") or change["origin_decision_id"]
        for node_id in dict.fromkeys([*proposal["evidence_ids"], bound]):
            transaction.put_edge(decision.id, node_id, "derived_from")
    return decision, True


def prepare_recommendation(service, recommendation_id: str, *, actor: str, proposal=None) -> dict:
    """Bind one current recommendation to an owner Decision; grants and changes nothing."""
    current = _current_recommendation(service, recommendation_id)
    if current is None:
        raise ServiceError(STALE, recommendation_id)
    if proposal is not None and proposal != current:
        raise ServiceError(ALTERED, recommendation_id)
    change = _resolved_change(service.graph, current)
    if change is None:
        raise ServiceError("recommendation.no_bounded_change", recommendation_id)
    decision, created = _open_decision(service.graph, current, change, actor)
    return {"decision_id": decision.id, "created": created, "recommendation": current, "change": change,
            "options": list(decision.payload["options"])}


def _bound_change(graph, decision) -> dict:
    """The change a recommendation card binds, refused when the card, its
    copy of the recommendation or its change no longer agree."""
    payload = decision.payload
    proposal, change = payload.get("recommendation") or {}, payload.get("change") or {}
    stored = graph.get(decision.id)
    body = {key: value for key, value in proposal.items() if key != "id"}
    if (stored is None or stored.digest != decision.digest
            or stored.provenance.get("creator") != RECOMMENDATION_ACTOR
            or payload.get("change_digest") != content_digest(change)
            or payload.get("recommendation_id") != proposal.get("id")
            or proposal.get("id") != content_digest(body)
            or [payload.get(key) for key in ("direction", "repository_identity", "action_class", "evidence_ids")]
            != [proposal.get(key) for key in ("direction", "repository_identity", "action_class", "evidence_ids")]):
        raise ServiceError(ALTERED, decision.id)
    approval_binding.revalidate(approval_binding.binding_of(decision),
                                digest=_binding_digest(proposal["id"], change))
    return change


def _owner(approver, channel) -> bool:
    return brain_trust.owner_authorization(SimpleNamespace(provenance={"creator": approver, "channel": channel}))


def _record_answer(graph, decision, choice: str, approver: str, channel: str):
    with graph.transaction() as transaction:
        if brain_trust._answers(graph, decision):
            raise ServiceError("decision.already_answered", decision.id)
        answer = transaction.put_node("Answer", {
            "choice": choice, "approver": approver, "recommendation_id": decision.payload["recommendation_id"],
            "change_digest": decision.payload["change_digest"]}, {"creator": approver, "channel": channel})
        transaction.put_edge(answer.id, decision.id, "answers")
    return answer


def _withdraw_autopilot(graph, card, answer) -> str:
    """Withdraw one Autopilot grant card; a second Answer ends its authority."""
    with graph.transaction() as transaction:
        if brain_delegation.answer_choice(graph, card) != "authorize":
            raise ServiceError(STALE, card.id)
        owner = answer.provenance["creator"]
        withdrawn = transaction.put_node("Answer", {
            "choice": brain_delegation.WITHDRAWN, "reason": "owner_accepted_recommendation",
            "approver": owner, "recommendation_answer_id": answer.id},
            {"creator": owner, "channel": answer.provenance["channel"]})
        transaction.put_edge(withdrawn.id, card.id, "answers")
    return withdrawn.id


def _remember_rule(graph, card, answer) -> str:
    """Answer the offering card with Grant through the existing consent path."""
    brain_trust.record_decision_answer(
        graph, card, "grant", answer.provenance["creator"], answer.provenance["channel"])
    return next(iter(iter_select(graph, "Decision", payload={
        "kind": brain_trust.RATIFICATION_GRANT_KIND, "origin_decision_id": card.id}))).id


def _apply(graph, answer, change) -> dict:
    """Apply the bound change for the owner the recorded Answer names."""
    if (not brain_trust.owner_authorization(answer) or answer.payload.get("approver") != answer.provenance["creator"]
            or answer.payload.get("change_digest") != content_digest(change)):
        raise ServiceError(OWNER_REQUIRED, answer.id)
    try:
        if change["effect"] == CHANGE_REVOKE_RULE:
            produced = brain_trust.revoke_ratification_grant(
                graph, change["delegation_id"], answer.provenance["creator"])["invalidation_id"]
        elif change["effect"] == CHANGE_WITHDRAW_AUTOPILOT:
            produced = _withdraw_autopilot(graph, graph.require(change["delegation_id"]), answer)
        else:
            produced = _remember_rule(graph, graph.require(change["origin_decision_id"]), answer)
    except brain_trust.MissionGradeError as exc:
        raise ServiceError(exc.code, exc.detail) from exc
    graph.put_edge(answer.id, produced, "produced")
    return {"effect": change["effect"], "record_id": produced}


def answer_recommendation(service, *, decision, mission_id, choice: str, approver: str, channel) -> dict:
    """The Decision/Answer handler for a prepared recommendation.

    Only the owner on an owner channel answers, whatever a caller claims.
    An accept is refused unless the card is unaltered and the recommendation
    and its resolved change are still current, then applies exactly that
    change; the closed card refuses any repeat.
    """
    del mission_id  # A recommendation card decides no Mission.
    if not _owner(approver, channel):
        raise ServiceError(OWNER_REQUIRED, "answer this from the browser or a device the owner marked")
    change = _bound_change(service.graph, decision)
    if choice == ACCEPT:
        current = _current_recommendation(service, decision.payload["recommendation_id"])
        if current is None or not _change_current(service.graph, current, change):
            raise ServiceError(STALE, decision.id)
    answer = _record_answer(service.graph, decision, choice, approver, channel)
    result = {"decision_id": decision.id, "choice": choice, "answer_id": answer.id}
    if choice == ACCEPT:
        result["applied"] = _apply(service.graph, answer, change)
    return result


def _effect(effect: str, verdict: str, kind: str, basis_id: str | None, **detail) -> dict:
    return {"effect": effect, "verdict": verdict,
            "basis": {"kind": kind, "id": basis_id, "detail": detail}}


def _constraint(effect: str, code: str, **detail) -> dict:
    return _effect(effect, HELD, BASIS_CONSTRAINT, code, code=code, **detail)


def _grant_record(service, delegated_by: str, before: str | None = None):
    """The owner's newest merge-delegation grant record, no later than
    ``before``, whose attribution is ``delegated_by``."""
    for answer in iter_select(service.graph, "Answer", payload={"choice": MERGE_GRANTED_CHOICE}):
        payload = answer.payload
        if before is not None and answer.created_at > before:
            continue
        if service.merge_grants.attribution({
                "granted_by": payload.get("approver"), "scope": payload.get("scope")}) == delegated_by:
            return answer
    return None


def _merge_grant_basis(service, slug, delegated_by, *, before=None, grant=None) -> dict | None:
    """The merge grant behind ``delegated_by``: its owner record when one
    exists, else the durable grant file when it carries that attribution."""
    record = _grant_record(service, delegated_by, before) if delegated_by else None
    if record is not None:
        payload = record.payload
        return {"id": record.id, "granted_by": payload.get("approver"), "granted_at": record.created_at,
                "label": payload.get("scope"), "repos": list(payload.get("repos") or [])}
    grant = grant or service.merge_grants.current()
    if grant is None or service.merge_grants.attribution(grant) != delegated_by:
        return None
    return {"id": MERGE_DELEGATION_ID, "granted_by": grant.get("granted_by"),
            "granted_at": grant.get("granted_at"), "label": grant.get("scope"),
            "repos": list(grant.get("repos") or [])}


def _owner_merge_answer(graph, mission_id: str, merged_by, before: str):
    """The newest owner Answer on one of the Build's cards, given by whoever
    the merge Receipt names, no later than the merge."""
    answers = [answer for _, decision in graph.neighbors(mission_id, edge_type="decides", direction="in")
               if decision.type == "Decision"
               for _, answer in graph.neighbors(decision.id, edge_type="answers", direction="in")
               if answer.type == "Answer" and answer.created_at <= before
               and merged_by in (answer.payload.get("approver"), answer.provenance.get("creator"))]
    return max(answers, key=lambda node: (node.created_at, node.id), default=None)


def _merged(service, mission, receipt, slug) -> dict:
    payload = receipt.payload
    delegated_by = payload.get("delegated_by")
    landed = {"repository": slug, "receipt_id": receipt.id, "commit": payload.get("sha"),
              "delegated_by": delegated_by}
    grant = _merge_grant_basis(service, slug, delegated_by, before=receipt.created_at)
    if grant is not None:
        grant_id = grant.pop("id")
        return _effect("merge", ALLOWED, BASIS_MERGE_GRANT, grant_id, **grant, **landed)
    answer = _owner_merge_answer(service.graph, mission.id, delegated_by, receipt.created_at) \
        if delegated_by else None
    return _effect("merge", ALLOWED, BASIS_OWNER_ANSWER, answer.id if answer is not None else None,
                   choice=answer.payload.get("choice") if answer is not None else None,
                   observed_via=payload.get("observed_via"), **landed)


def _delivered(service, bundle) -> tuple[str | None, str | None]:
    """The newest delivered head and whether an approving binding review
    names it (the service's own reviewed-head reading)."""
    for run in reversed(bundle.runs):
        if run.pull_requests:
            head = run.pull_requests[-1].payload.get("head_commit")
            reviewed = service._approved_review_head(run.run.id)
            return head, reviewed if head and reviewed == head else None
    return None, None


def _lane_hold(service, mission) -> dict | None:
    try:
        lane = service._recorded_lane(mission.id, payload=mission.payload)
        profile = workflow_profiles.lane_profile(lane)
    except (ServiceError, ValueError, KeyError) as exc:
        # An unreadable lane binding refuses every automatic merge.
        return _constraint("merge", "automatic_merge_not_allowed",
                           reason=getattr(exc, "code", None) or str(exc))
    if profile.allows_automatic_merge:
        return None
    provenance = lane.get("provenance") or {}
    return _constraint("merge", "automatic_merge_not_allowed", workflow_mode=profile.name,
                       profile_version=profile.version, lane_source=provenance.get("source"),
                       approval_answer_id=provenance.get("answer_id"))


def _merge_holds(service, mission, bundle, slug) -> list[dict]:
    holds = []
    if not policy_mod.get_bool("github.automerge"):
        holds.append(_constraint("merge", "automerge_disabled", policy_key="github.automerge"))
    grant = service.merge_grants.current()
    if grant is None or not service.merge_grants.covers(grant, slug):
        holds.append(_constraint("merge", "grant_scope", repository=slug, grant_active=grant is not None,
                                 grant_repos=list((grant or {}).get("repos") or [])))
    lane = _lane_hold(service, mission)
    if lane is not None:
        holds.append(lane)
    guarded = decision_packet._guarded(
        [str(path) for path in mission_contract(mission.payload).writable_paths])
    head, reviewed = _delivered(service, bundle)
    if guarded and reviewed is None:
        holds.append(_effect("merge", HELD, BASIS_GUARDED, GUARDED_PATHS_KEY,
                             paths=guarded, delivered_head=head, binding_review_head=None))
    return holds


def _merge_effect(service, mission, bundle) -> list[dict]:
    slug = mission_contract(mission.payload).repository.slug or None
    merges = [receipt for receipt in bundle.receipts if receipt.payload.get("effect") == "merge"]
    if merges:
        return [_merged(service, mission, merges[-1], slug)]
    holds = _merge_holds(service, mission, bundle, slug)
    if holds:
        return holds
    grant = service.merge_grants.current()
    basis = _merge_grant_basis(service, slug, service.merge_grants.attribution(grant), grant=grant)
    grant_id = basis.pop("id")
    return [_effect("merge", PENDING, BASIS_MERGE_GRANT, grant_id, repository=slug, **basis)]


def _mission_actions(graph, mission_id: str) -> list:
    """The Brain's own action Events naming this Build, oldest first."""
    found = {}
    for key in ("mission_id", "target.mission_id"):
        for event in iter_select(graph, "Event", payload={"kind": brain_trust.ACTION_EVENT_KIND, key: mission_id},
                                 provenance={"creator": brain_trust.OPERATOR_ACTOR}):
            found[event.id] = event
    return [found[key] for key in sorted(found)]


def _answers(graph, decision_id: str) -> list:
    return sorted((node for _, node in graph.neighbors(decision_id, edge_type="answers", direction="in")
                   if node.type == "Answer"), key=lambda node: node.id)


def _owner_card_basis(graph, decision_id: str, *, refused: frozenset) -> tuple[str, str | None, dict]:
    answers = [node for node in _answers(graph, decision_id)
               if node.provenance.get("creator") != brain_trust.RATIFICATION_GRANT_ACTOR]
    if not answers:
        return PENDING, decision_id, {"decision_id": decision_id, "choice": None}
    answer = answers[-1]
    choice = answer.payload.get("choice")
    return (HELD if choice in refused else ALLOWED), answer.id, {
        "decision_id": decision_id, "choice": choice, "approver": answer.payload.get("approver")}


def _rule_use(graph, event):
    return next(iter(iter_select(graph, "Receipt", payload={
        "effect": brain_trust.RATIFICATION_GRANT_CONSUMPTION_KIND, "action_event_id": event.id},
        provenance={"creator": brain_trust.RATIFICATION_GRANT_ACTOR})), None)


def _ratification_card(graph, event):
    return next((node for _, node in graph.neighbors(event.id, edge_type="decides", direction="in")
                 if node.type == "Decision" and node.payload.get("kind") == brain_trust.RATIFICATION_KIND),
                None)


def _brain_action(graph, event) -> dict:
    payload = event.payload
    effect = "brain_action"
    head = {"action": payload.get("action"), "event_id": event.id, "status": payload.get("status")}
    if payload.get("status") == "denied":
        paths = list((payload.get("eligibility") or {}).get("enforcement_paths") or [])
        return {**_constraint(effect, "enforcement_floor", paths=paths, report=payload.get("report")), **head}
    binding = payload.get("goal_delegation")
    if payload.get("authorization_mode") == brain_delegation.AUTHORIZATION_MODE and isinstance(binding, dict):
        return {**_effect(effect, ALLOWED, BASIS_AUTOPILOT, binding.get("decision_id"),
                          goal_id=binding.get("goal_id")), **head}
    use = _rule_use(graph, event)
    if use is not None:
        return {**_effect(effect, ALLOWED, BASIS_RULE, use.payload.get("grant_id"), receipt_id=use.id,
                          answer_id=use.payload.get("answer_id"),
                          ratification_decision_id=use.payload.get("decision_id")), **head}
    if payload.get("authorization_id"):
        verdict, basis_id, detail = _owner_card_basis(
            graph, payload["authorization_id"], refused=frozenset({"reject"}))
        return {**_effect(effect, HELD if payload.get("status") == "rejected" else verdict,
                          BASIS_OWNER_ANSWER, basis_id, **detail), **head}
    card = _ratification_card(graph, event)
    if card is not None:
        verdict, basis_id, detail = _owner_card_basis(graph, card.id, refused=frozenset({"reverse"}))
        return {**_effect(effect, verdict, BASIS_OWNER_ANSWER, basis_id, **detail), **head}
    # Learned trust alone grants nothing: no card or grant answers for it yet.
    return {**_effect(effect, PENDING, BASIS_OWNER_ANSWER, None, decision_id=None,
                      authorization_mode=payload.get("authorization_mode")), **head}


def explain_authority(service, mission_id: str) -> dict:
    """Which authority allowed or held one Build's merge and each Brain
    action on it, read from existing records; it never writes."""
    from .build_product import BuildProductError
    graph = service.graph
    mission = graph.get(mission_id)
    if mission is None or mission.type != "Mission":
        raise BuildProductError("build.not_found", "Build does not exist")
    bundle = collect_mission_bundle(graph, mission.id)
    return {"mission_id": mission.id,
            "effects": [*_merge_effect(service, mission, bundle),
                        *(_brain_action(graph, event) for event in _mission_actions(graph, mission.id))]}
