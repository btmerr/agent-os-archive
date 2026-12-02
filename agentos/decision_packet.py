"""Risk-aware decision packets (roadmap E10, first slice).

An open decision card already carries its question, options and their
effects. The packet puts the rest of what an approver needs beside it, read
from the bound mission and the card's own binding, so an unsafe change is
visible without reading a transcript:

- action: the exact mission digest and base commit the answer binds;
- affected: repository, writable paths, network, engines and size limits;
- rule: whether the guarded lane applies, and which guarded paths matched;
- risk: the bound Mission's existing risk tier and where it was read from,
  never the card's notification urgency;
- consequence: what each option does, and what happens if nobody answers;
- evidence: the spec readiness verdict the card was raised with;
- governance: current configuration digests and changes since the card;
- expiry: when the binding stops being answerable (a stale card never runs);
- recovery: how to back out;
- risk_flags: agent-instruction or enforcement paths, credential-shaped
  paths, network access, and limits far above the usual Build.
- code_map: the bound mission's requirement and planned impact trace when
  its repository checkout is on disk.
"""

from __future__ import annotations

from datetime import datetime, timezone
import fnmatch
import re
from urllib.parse import quote

from . import block_remedy, governance_config, impact_map, queue_groom, system_health
from .errors import ServiceError
from .mission_contract import mission_contract

#: Credential-shaped paths a Build should rarely need to write.
CREDENTIAL_PATTERNS = ("*.pem", "*.key", "*id_rsa*", "*id_ed25519*", ".env", ".env.*", "*secret*",
                       "*credential*", "*.p12", "*token*")
#: Limits far above a typical Build (median MERGED: 4 files, about 800 lines).
LARGE_FILES, LARGE_LINES = 20, 2000


def _matches(path: str, patterns) -> list[str]:
    name = path.rsplit("/", 1)[-1]
    return [pattern for pattern in patterns
            if fnmatch.fnmatch(path, pattern) or fnmatch.fnmatch(name, pattern)
            or (pattern.endswith("/*") and path.startswith(pattern[:-1]))
            or (pattern.endswith("*") and path.startswith(pattern.rstrip("*")))]


def risk_flags(payload: dict) -> list[dict]:
    from . import policy
    contract = mission_contract(dict(payload))
    flags = []
    paths = [str(path) for path in contract.writable_paths]
    for path in paths:
        hit = _matches(path, policy.AGENT_INSTRUCTION_PATHS)
        if hit:
            flags.append({"flag": "agent_instructions", "path": path,
                          "why": "changes what future agents are told or which tools run"})
        if _matches(path, policy.GOVERNANCE_GUARDED_PATHS):
            flags.append({"flag": "enforcement_core", "path": path,
                          "why": "changes the code that enforces approvals and review"})
        if _matches(path, CREDENTIAL_PATTERNS):
            flags.append({"flag": "credential_path", "path": path,
                          "why": "a credential-shaped file is writable"})
    if payload.get("network"):
        flags.append({"flag": "network", "why": "the run may reach the network",
                      "destinations": list(payload.get("network_destinations") or [])})
    limits = contract.limits
    if int(limits.max_files or 0) > LARGE_FILES or int(limits.max_diff_lines or 0) > LARGE_LINES:
        flags.append({"flag": "large_change", "why": f"limits above {LARGE_FILES} files or {LARGE_LINES} lines",
                      "limits": {"max_files": limits.max_files, "max_diff_lines": limits.max_diff_lines}})
    if not paths:
        flags.append({"flag": "unbounded_scope", "why": "no writable paths: the run may write anywhere"})
    return flags


def _guarded(paths) -> list[str]:
    from . import policy
    patterns = [*policy.get_globs("workflow.guarded_paths"), *policy.GOVERNANCE_GUARDED_PATHS,
                *policy.AGENT_INSTRUCTION_PATHS]
    return sorted({path for path in paths if _matches(path, patterns)})


def _browser_acceptances(payload, observations):
    from .criterion_browser import KIND
    from .mission import mission_digest
    digest = mission_digest(dict(payload))
    accepted = {}
    for observation in observations:
        if observation.get("kind") != KIND or observation.get("mission_digest") != digest:
            continue
        for check in observation.get("checks", []):
            if type(check.get("passed")) is bool:
                accepted[check.get("criterion")] = {
                    "acceptance": "passed" if check["passed"] else "failed",
                    "head_commit": observation.get("head_commit")}
    return accepted


def _ui_omissions(paths, requirements):
    ui_change = any(path.startswith(("agentos/web/", "apps/ios/"))
                    or path.lower().endswith((".html", ".css", ".js", ".swift")) for path in paths)
    if not ui_change:
        return []
    omissions = []
    if not any(row["proof_type"] in {"browser", "command"} for row in requirements):
        omissions.append("ui_behavior_unproved")
    if not any(re.search(r"error|empty|fail|invalid|offline", row["criterion"], re.I)
               for row in requirements):
        omissions.append("error_state_unstated")
    return omissions


def product_intent(payload, observations=(), previous=None):
    """Project required behavior; only digest-bound browser observations prove acceptance.

    Observations are recorded Event payloads, ordered oldest to newest.
    Reference images describe intent and never supply a test result.
    """
    from .outcome import _criterion_obligations
    contract = mission_contract(payload)
    accepted = _browser_acceptances(payload, observations)
    requirements = []
    for obligation in _criterion_obligations(payload, contract.success_criteria):
        row = {"criterion": obligation["criterion"], "proof_type": obligation["required_proof_type"]}
        if row["proof_type"] == "browser":
            row.update(accepted.get(row["criterion"], {"acceptance": "unobserved", "head_commit": None}))
        requirements.append(row)
    paths = [str(path) for path in contract.writable_paths]
    return {
        "requirements": requirements,
        "omissions": _ui_omissions(paths, requirements),
        "dropped_requirements": [criterion for criterion in mission_contract(previous).success_criteria
                                 if criterion not in contract.success_criteria],
        "reference_images": [{"path": path, "counts_as_evidence": False} for path in paths
                             if path.lower().endswith((".png", ".jpg", ".jpeg", ".webp", ".gif"))],
    }


def _related(graph, identity, edge_type, node_type, direction="out"):
    return [node for _, node in graph.neighbors(identity, edge_type=edge_type, direction=direction)
            if node.type == node_type]


def _target_state(graph, decision, now):
    """``(state, answer facts, expiry facts)`` for a notified Decision.

    The earliest Answer closes the card: Agent OS's own ``withdrawn`` Answer
    reads as an expiry with its time and reason, any other as answered. An
    unanswered card is expired once its bound deadline passed, as
    ``approval_binding.revalidate`` would refuse it; an unbound card stays open.
    """
    from .approval_binding import binding_of, parse_time
    binding = binding_of(decision)
    expires_at = binding.get("expires_at") if binding is not None else None
    answers = _related(graph, decision.id, "answers", "Answer", "in")
    if answers:
        first = min(answers, key=lambda node: (node.created_at, node.id))
        if first.payload.get("choice") == "withdrawn":
            return "expired", None, {"expires_at": expires_at, "withdrawn_at": first.created_at,
                                     "reason": first.payload.get("reason") or "withdrawn"}
        return "answered", {"choice": first.payload.get("choice"),
                            "approver": first.payload.get("approver") or first.provenance.get("creator"),
                            "channel": first.provenance.get("channel"),
                            "answered_at": first.created_at}, None
    deadline = parse_time(expires_at)
    if binding is not None and (deadline is None or now > deadline):
        return "expired", None, {"expires_at": expires_at, "withdrawn_at": None,
                                 "reason": "expires_at_passed"}
    return "open", None, None


def notification_target(graph, kind: str, target_id: str, *, now: datetime | None = None) -> dict:
    """Resolve a notification against current graph facts without writing.

    A Decision target reports ``state`` open, answered or expired with the
    facts that closed it; a Build target names no Decision and has no state.
    """
    target = graph.get(target_id)
    expected_type = {"decision": "Decision", "build": "Mission"}.get(kind)
    if target is None or expected_type is None or target.type != expected_type:
        raise ServiceError("notification_target.unknown", "Unknown notification target.")
    decision = target if kind == "decision" else None
    builds = _related(graph, target.id, "decides", "Mission") if decision else [target]
    if not builds:
        raise ServiceError("notification_target.unbound", "This Decision has no Build.")
    build = builds[0]
    route = f"/work#/builds/{quote(build.id, safe='')}"
    state, answer, expiry = None, None, None
    if decision:
        route += f"/decision/{quote(decision.id, safe='')}"
        state, answer, expiry = _target_state(graph, decision, now or datetime.now(timezone.utc))
    return {"build_id": build.id, "decision_id": decision.id if decision else None,
            "route": route,
            "open": bool(decision and not _related(graph, decision.id, "answers", "Answer", "in")),
            "state": state, "answer": answer, "expiry": expiry}


def _conversation_parents(graph, frontier, seen):
    return {node.id: node for current in frontier
            for node in _related(graph, current.id, "supersedes", "Conversation")
            if node.id not in seen}


def _previous_proposal(graph, mission_id):
    frontier = _related(graph, mission_id, "proposes", "Conversation", "in")
    seen = {node.id for node in frontier}
    for _ in range(50):
        parents = _conversation_parents(graph, frontier, seen)
        if not parents:
            break
        proposals = [node for parent in parents.values()
                     for node in _related(graph, parent.id, "proposes", "Mission")
                     if node.id != mission_id]
        if proposals:
            return dict(proposals[0].payload)
        seen.update(parents)
        frontier = list(parents.values())
    return None


def _mission_product_intent(graph, mission):
    if mission is None:
        return product_intent({})
    events = _related(graph, mission.id, "produced", "Event")
    events.sort(key=lambda node: (node.created_at, node.id))
    return product_intent(dict(mission.payload), [dict(node.payload) for node in events],
                          _previous_proposal(graph, mission.id))


def build_packet(graph, row: dict, *, now: datetime | None = None) -> dict:
    """Enrich an open-card projection with its authoritative Decision facts."""
    decision = graph.require(row["decision_id"])
    row = {**row, **{key: decision.payload.get(key) for key in (
        "approval_binding", "mission_digest", "base_commit", "spec_readiness",
        "grant_offer", "repository_identity", "repo_root")}}
    mission = graph.get(str(row.get("mission_id") or ""))
    payload = dict(mission.payload) if mission is not None else {}
    value = packet(row, payload, now=now, recorded=dict(decision.payload))
    value["remember"] = _remember_section(graph, row, payload, now)
    value["product_intent"] = _mission_product_intent(graph, mission)
    value["requirements"] = requirements_section(payload)
    return value


def requirements_section(payload: dict) -> dict | None:
    """The Idea's whole scope and what this Build delivers of it, or None."""
    from .idea_requirements import ledger
    requirements, delivered = ledger(payload)
    if not requirements:
        return None
    covers = set(payload.get("covers") or ())
    rows = [{**item, "status": ("delivered" if item["id"] in delivered else
                                "this_build" if item["id"] in covers else "open")}
            for item in requirements]
    return {"rows": rows,
            "remaining_after": [row["id"] for row in rows if row["status"] == "open"]}


def settlement(graph, decision_id: str) -> dict | None:
    """Read the winning answer and the bound Build's current delivery state."""
    from . import projections
    decision = graph.get(decision_id)
    if decision is None or decision.type != "Decision":
        return None
    answers = [node for _, node in graph.neighbors(
        decision_id, edge_type="answers", direction="in") if node.type == "Answer"]
    if not answers:
        return None
    answer = min(answers, key=lambda node: (node.created_at, node.id))
    mission = next((node for _, node in graph.neighbors(
        decision_id, edge_type="decides", direction="out") if node.type == "Mission"), None)
    rows = projections.canonical_mission_rows(
        graph, mission_id=mission.id, tolerate_missing=True) if mission else []
    state = rows[0]["state"] if rows else None
    delivery = {"MERGED": "merged", "DRAFT_READY": "delivered not merged",
                "FAILED": "not delivered", "CANCELLED": "not delivered"}
    return {"choice": answer.payload.get("choice"),
            "approver": answer.payload.get("approver") or answer.provenance.get("creator"),
            "channel": answer.provenance.get("channel"), "created_at": answer.created_at,
            # Null when the Answer carried no note.
            "note": answer.payload.get("note"),
            "mission_id": mission.id if mission else None, "mission_state": state,
            "delivery_label": delivery.get(state, "in progress")}


DECISION_NOTE_MAX_CHARS = 1000
# Answers that never reach record_decision_answer: MissionService's
# _answer_by_kind table, pipeline recovery and queue groom by kind, the rest
# by kind and choice.
_DEDICATED_ANSWER_KINDS = frozenset({
    block_remedy.KIND, "pipeline_recovery", "engine_reroute", "envelope_amendment",
    "fix_exhausted_disposition", "github_quota_recovery", "recovery_unpark",
    "delivery_recovery", "merged_head_mismatch",
    queue_groom.RETIREMENT_BATCH_KIND, queue_groom.RETIREMENT_SUGGESTION_KIND})
_DEDICATED_ANSWER_CHOICES = frozenset({("wedged_idle", "cancel_run"), *(
    (kind, system_health.APPROVE_ACTION) for kind in system_health.KINDS)})


def checked_answer_note(decision, choice: str, note: object) -> str | None:
    """The note to store on this Answer; refused before anything is recorded.

    The length limit applies to the raw string, so an over-long blank note is
    refused; a blank note within the limit is no note. ``approve`` and the
    dedicated answer paths write their own Answer (or none), so a note sent
    to one would be dropped.
    """
    if note is None:
        return None
    if not isinstance(note, str) or len(note) > DECISION_NOTE_MAX_CHARS:
        raise ServiceError("decision.note_invalid", "note must be a string of at "
                           f"most {DECISION_NOTE_MAX_CHARS} characters")
    if not note.strip():
        return None
    kind = decision.payload.get("kind")
    if (choice == "approve" or kind in _DEDICATED_ANSWER_KINDS
            or (kind, choice) in _DEDICATED_ANSWER_CHOICES):
        raise ServiceError("decision.note_unsupported",
                           "this answer records no note; send it without one")
    return note


def _remember_section(graph, row, payload, now):
    from . import brain_trust
    offer = row.get("grant_offer") or {}
    scope = offer.get("scope") or {}
    repository = (payload["repository"] if "repository" in payload else None) or {}
    identities = {identity for identity in (
        scope.get("repository_identity"), row.get("repository_identity"),
        row.get("repo_root"), repository.get("root"), repository.get("slug")) if identity}
    return {
        "offered_rule": _offered_rule(offer),
        "active_grants": [grant for grant in brain_trust.ratification_grants(graph, now=now)
                          if grant["active"] and identities.intersection(
                              (grant["repository"], grant["scope"].get("repo_root")))],
        "grants_route": "/api/v1/brain/ratification-grants",
    }


def _offered_rule(offer: dict) -> dict | None:
    if not offer:
        return None
    scope = offer.get("scope") or {}
    return {"action_class": scope.get("action_class"),
            "repository": scope.get("repository_identity"), "scope": dict(scope),
            "use_limit": offer.get("use_limit"), "expiry_seconds": offer.get("expiry_seconds")}


def _spoken(value) -> str:
    return str(value or "unrecorded").replace("_", " ")


def _grant(facts) -> str:
    offer = facts.get("grant_offer") or {}
    return (f"Ratifies this action and automatically ratifies up to {offer.get('use_limit')} matching actions "
            f"in the offered exact scope for {int(offer.get('expiry_seconds') or 0) // 60} minutes; it "
            "authorizes no execution, approval, merge or wider scope.")


def _trust_if_ignored(facts) -> str:
    window = facts.get("auto_ratify_window_seconds")
    if type(window) is int and window > 0:
        return (f"An eligible completed action is ratified automatically once its {window}-second window "
                "passes; nothing is undone.")
    return "The completed action stays unjudged: its trust streak does not change and nothing is undone."


def _approve_action(facts) -> str:
    action = facts.get("recovery_action") or {}
    return (f"Runs the recorded recovery action {action.get('name')} exactly once ({action.get('summary')}) "
            "and records whether it applied or failed.")


_CLOSES = "Closes this notice only; "
#: Answer copy per Decision kind, read from each kind's own answer path: what
#: the card leaves in place when nobody answers, and each option's effect.
#: Recorded producer copy wins; this fills what the producer left out and
#: replaces shared option copy that describes another kind's answer path.
KIND_COPY = {
    "operator_brain.dependency_blocked": (
        "The Idea stays blocked on its unmet dependencies and this notice stays open.",
        {"acknowledge": _CLOSES + "the dependencies stay unmet and the Idea is not re-queued or planned."}),
    "operator_brain.transport_degraded": (
        "The notice stays open; Operator Brain keeps attempting turns on that transport, which is how it "
        "observes recovery.",
        {"acknowledge": _CLOSES + "it does not reset, repair or switch the failing transport."}),
    "operator_brain.planning_question": (
        "The Idea keeps waiting for your answer to the planner in Work; the card withdraws once that "
        "question closes.",
        {"dismiss": "Closes this card; the Idea still waits for your answer to the planner in Work and this "
                    "revision does not ask again."}),
    "operator_brain.authorization": (
        lambda facts: (f"The proposed {_spoken(facts.get('action'))} does not run from this card; it is withdrawn "
                       "if its target moves on, or carried out under a later delegation grant that covers it."),
        {"authorize": lambda facts: (
            f"Lets Operator Brain carry out this {_spoken(facts.get('action'))} proposal once, bound to the "
            "recorded action and target; nothing else is authorized."),
         "reject": lambda facts: (
             f"Declines the {_spoken(facts.get('action'))} proposal; Operator Brain records it as rejected "
             "and changes nothing.")}),
    "operator_brain.goal_delegation": (
        "No delegation takes effect; Operator Brain still asks before each action this card would cover.",
        {"authorize": lambda facts: (
            f"Delegates {', '.join(map(_spoken, facts.get('action_classes') or ())) or 'no action classes'} "
            f"for this Goal in {_spoken(facts.get('scope_kind'))} scope"
            f"{' with autonomous decisions' if facts.get('decision_mode') == 'autonomous' else ''}; covered "
            "actions then run without a separate ask, within the recorded limits."),
         "reject": "Keeps asking: Operator Brain gets no delegation from this card for any covered action."}),
    "operator_brain.maintenance_delegation": (
        "The listed Mission families stay under current authority; no maintenance delegation exists.",
        {"authorize": lambda facts: (
            f"Delegates {', '.join(map(_spoken, facts.get('actions') or ()))} for the "
            f"{len(facts.get('scopes') or ())} listed Mission families while this Goal is active, each "
            "limited to its recorded paths, resource limits and runtime authority."),
         "reject": "Keeps current authority: the listed Mission families get no maintenance delegation."}),
    "operator_brain.trust_ratification": (_trust_if_ignored, {
        "ratify": "Counts this completed action as one ratification toward trust graduation for its "
                  "repository and action class; it authorizes nothing new.",
        "reverse": "Resets the trust streak for this repository and action class to zero; the completed "
                   "action is not undone.",
        "grant": _grant}),
    "operator_brain.goal_ratification": (
        "The delegated effects stay recorded without your Goal judgment; trust for the listed action "
        "classes does not change.",
        {"ratify": "Credits each listed action class once for this Goal when every one of its effects passed "
                   "audit and ended MERGED or ALREADY_SATISFIED; nothing runs.",
         "reverse": "Resets trust for the listed action classes; the delegated effects are not undone."}),
    "connector_device.pairing": (
        lambda facts: f"The device stays unpaired; this challenge expires at {facts.get('expires_at')}.",
        {"approve": "Pairs this connector device only if its signature over this challenge verifies against "
                    "its registered key; the challenge is then used up.",
         "reject": "Uses up this pairing challenge as rejected; the device stays unpaired."}),
    "block_remedy": (None, {
        "approve_remedy": "Sends exactly the drafted corrective reply to this mission's planning conversation "
                          "so the planner proposes a replacement; refused if the block or draft changed.",
        "reject": "Records the rejection; the mission stays blocked and the drafted remedy is not sent.",
        "escalate": "Pages a person about this blocked mission with an offer to re-send the drafted remedy "
                    "as a fresh card; nothing is replanned now."}),
    "envelope_amendment": (None, {
        "approve_amendment": lambda facts: (
            f"Adds only {facts.get('denied_destination')} to this run's network allowlist, then re-runs "
            "verification and review on the same candidate under the widened envelope."),
        "reject_amendment": "Marks this Build failed without widening its network allowlist; verification "
                            "and delivery do not resume."}),
    "wedged_idle": (None, {
        "cancel_run": "Stops only this wedged run; the Build keeps its approval and returns to APPROVED "
                      "instead of being cancelled."}),
    "deploy_gate_red": (None, {
        "acknowledge": _CLOSES + "it never re-gates the tree, and deploys stay parked until a fixing commit "
                                 "lands."}),
    "worker_heartbeat_stale": (None, {
        "acknowledge": _CLOSES + "admission stays fail-closed until the worker heartbeat returns."}),
    "operator_attention": (None, {
        "acknowledge": _CLOSES + "no recovery action runs and the condition itself is not repaired.",
        "approve_action": _approve_action}),
}
#: Shared option copy that misstates the shared answer path itself.
OPTION_COPY = {
    "let_finish": "Clears the card's blocked note and lets the run continue to its budget; nothing is "
                  "cancelled.",
}


def presentation(decision: dict, recorded: dict | None, payload: dict | None) -> dict:
    """Risk tier, consequence and per-option effects for one open card.

    Risk is the existing Mission classification (the evidence pack's tier,
    else the Mission's routing tier, else its repository and write scope),
    never the card's notification urgency; a card bound to no Mission has
    none. An option no copy describes stays out of ``options`` rather than
    being described by its own label.
    """
    from .routing import RISK_TIERS, evidence_risk_tier
    from .service import DECISION_OPTION_EFFECTS
    facts = {**decision, **(recorded or {})}
    kind = facts.get("kind") or decision.get("kind")
    fallback, copy = KIND_COPY.get(kind, (None, {}))
    stated = (decision if recorded is None else recorded).get("option_effects")
    known = {**DECISION_OPTION_EFFECTS, **OPTION_COPY, **copy, **(stated if isinstance(stated, dict) else {})}
    effects = {}
    for option in facts.get("options") or []:
        text = known.get(option)
        text = text(facts) if callable(text) else text
        if isinstance(text, str) and text.strip():
            effects[option] = text
    consequence = facts.get("consequence_if_ignored") or (fallback(facts) if callable(fallback) else fallback)
    tier, source = (facts.get("evidence_pack") or {}).get("risk_tier"), "evidence_pack"
    if tier not in RISK_TIERS and payload:
        contract = mission_contract(payload)
        tier, source = contract.routing.risk_tier, "mission_routing"
        if tier not in RISK_TIERS:
            tier, source = evidence_risk_tier(
                dict(contract.repository.values), [str(path) for path in contract.writable_paths]), "mission_scope"
    return {"kind": kind, "risk": {"tier": tier, "source": source} if tier in RISK_TIERS else
            {"tier": None, "source": None}, "options": effects, "if_ignored": consequence}


def packet(decision: dict, payload: dict | None, *, now: datetime | None = None,
           recorded: dict | None = None) -> dict:
    """The packet for one open decision row and its bound mission payload (None when it binds none).

    ``recorded`` is the Decision node's own payload; without it the row is read as the recorded card.
    """
    from .approval_binding import BINDING_FIELD, parse_time
    now = now or datetime.now(timezone.utc)
    payload = dict(payload or {})
    binding = decision.get(BINDING_FIELD) or {}
    deadline = parse_time(binding.get("expires_at"))
    contract = mission_contract(payload)
    repository = contract.repository
    paths = [str(path) for path in contract.writable_paths]
    guarded = _guarded(paths)
    governance = governance_config.snapshot()
    shown = presentation(decision, recorded, payload)
    return {
        "schema": "agentos.decision-packet.v1",
        "decision_id": decision.get("decision_id"), "kind": shown["kind"],
        "risk": shown["risk"],
        "action": {"mission_id": decision.get("mission_id"), "mission_digest": decision.get("mission_digest"),
                   "base_commit": decision.get("base_commit") or repository.base_commit or None},
        "affected": {"repository": repository.slug or repository.root or None, "writable_paths": paths,
                     "network": bool(contract.network), "engine": contract.engine,
                     "limits": dict(contract.limits.values) or None},
        "rule": {"lane": "guarded" if guarded else "fast", "guarded_paths_matched": guarded},
        "consequence": {"options": shown["options"], "if_ignored": shown["if_ignored"]},
        "evidence": {"spec_readiness": decision.get("spec_readiness")},
        "governance": {**governance, "report": governance_config.report(
            binding.get("governance") or {}, governance)},
        "expiry": {"expires_at": binding.get("expires_at"),
                   "answerable": bool(deadline and deadline > now)},
        "recovery": "Cancel the Build, or reply to its planning conversation for a revised spec; "
                    "a revision is a new mission with a new digest and a new approval.",
        "risk_flags": risk_flags(payload) if payload else [],
        "code_map": impact_map.plan_section(repository.root, payload),
        "product_intent": product_intent(payload),
    }
