"""Repository autopilot: a standing Operator goal scoped to every idea the
owner queues in one repository, and the one grant that lets the Brain plan,
approve, and shepherd them.

An exact-scope goal names Idea and Mission ids; autopilot names a
repository instead. Scope is recomputed from the graph on every sense: the
current owner-queued Idea heads in this repository (owner = a creator that
is neither the Brain, the service, nor a policy actor, judged on the Idea
family's root so a re-queued head cannot launder a machine-queued idea).
Everything else the Brain may do under the grant is unchanged: enforcement
paths refuse, approval requires the guarded lane, retries need a recorded
diagnosis and budget, pausing or completing the goal revokes the grant.
"""

from __future__ import annotations
from .storage.node_reads import iter_select

from collections.abc import Mapping
from pathlib import Path
import time

from . import brain_delegation, brain_trust
from .storage.node_reads import select as select_nodes
from .intent_trace import resolve_conversation_idea, resolve_origin_idea

SCOPE_TAG = "brain-scope:repository_owner_queued"
SCOPE_KIND = brain_delegation.SCOPE_REPOSITORY
ADOPT_ALL_POLICY_KEY = "brain.autopilot_adopts_machine_queued"
PROTECTED_POLICY_KEY = "brain.autopilot_includes_protected_paths"


def repository_scope_kind() -> str:
    """The scope a NEW repository grant asks for; an answered card keeps its own."""
    from . import policy
    try:
        adopt_all = policy.get_bool(ADOPT_ALL_POLICY_KEY)
    except Exception:
        adopt_all = False
    return brain_delegation.SCOPE_REPOSITORY_ALL if adopt_all else SCOPE_KIND
AUTOPILOT_STATEMENT = (
    "Autopilot: plan, approve, and shepherd every idea the owner queues "
    "in this repository.")
ASSIGNMENT_TARGET_CAP = 60
ASSIGNMENT_EVENT = "operator_brain.repository_assignment"
OWNER_QUESTION_KIND = "operator_brain.planning_question"
HOLD_EVENT = "operator_brain.hold"
PLANNING_QUESTION_ROWS = 5
REPOSITORY_REFRESH_SECONDS = 120.0


def is_repo_scoped(intent) -> bool:
    tags = intent.payload.get("tags") if intent is not None else None
    return isinstance(tags, (list, tuple)) and SCOPE_TAG in tags


def scope_kind(intent) -> str:
    from .brain import OperatorBrain
    if is_repo_scoped(intent):
        return repository_scope_kind()
    if OperatorBrain._named_goal_target_ids(intent):
        return brain_delegation.SCOPE_EXACT
    return brain_delegation.SCOPE_GOAL_BOUND


def pinned_scope(brain, intent) -> bool:
    """Whether the goal's cohort is closed: it names exact targets, or it
    is a repository autopilot. Either way the Brain may not widen it with
    submitted ideas or repository-wide gate repairs."""
    return bool(brain._named_goal_target_ids(intent)) or is_repo_scoped(intent)


def cohort_targets(brain, intent, named_targets: list) -> list:
    """The named cohort, or for autopilot whatever the owner has queued
    here right now."""
    if not is_repo_scoped(intent):
        return named_targets
    return owner_idea_heads(brain)


def assignment_cap(intent) -> int:
    return ASSIGNMENT_TARGET_CAP if is_repo_scoped(intent) else 20


def assignment_window(brain, intent, nodes: list) -> list:
    """The capped targets, ordered so the cap never hides the next plannable Idea.

    The repository cohort is every live Idea head in creation order. Project
    headers, Ideas in planning and Ideas waiting on a dependency cannot be
    planned. On 2026-11-09 they filled all 60 places: 98 heads were live,
    each queued Idea in the window waited on a step outside it or stuck in
    planning, and nothing was planned for ten hours. Queued Ideas whose
    dependencies are met come first, then queued Ideas that wait, then Ideas
    in planning, then the rest, each in creation order. A named goal keeps
    the order its statement gives.
    """
    if not is_repo_scoped(intent):
        return nodes[:assignment_cap(intent)]

    def rank(node) -> int:
        status = node.payload.get("status") if node.type == "Idea" else None
        if status == "queued":
            return 1 if brain_delegation.unmet_dependencies(brain.graph, node) else 0
        return 2 if status == "planning" else 3
    return sorted(nodes, key=rank)[:assignment_cap(intent)]


def delegate(brain, classified: dict, previous: dict | None) -> dict:
    """The owner's commands: /delegate-approvals, /autopilot, /repo."""
    from .brain import BrainError
    command, target = classified.get("command"), classified.get("target")
    if command in {'delegate-maintenance', 'revoke-maintenance'}:
        from .brain_maintenance import owner_command
        return {**classified, **owner_command(brain, command, target)}
    if command == "repo":
        return assign_repository(brain, str(target or ""))
    if target:
        raise BrainError("brain.command_takes_no_argument", command)
    if command == "autopilot":
        return enable(brain, previous)
    intent = brain._active_intent_node()
    if intent is None:
        raise BrainError("brain.active_goal_required")
    idea_ids, mission_ids = delegation_targets(brain, intent)
    return {
        **classified, **open_grant(brain, intent, idea_ids, mission_ids),
        "standing_intent": previous,
    }


def _policy_on(key) -> bool:
    from . import policy
    try:
        return policy.get_bool(key)
    except Exception:
        return False


def open_grant(brain, intent, idea_ids, mission_ids) -> dict:
    """Open the goal's delegation card, notifying only for a new Decision."""
    from .brain import BRAIN_EPOCH
    decision, created = brain_delegation.create_decision(
        brain.graph, goal=intent, idea_ids=idea_ids,
        mission_ids=mission_ids, scope_kind=scope_kind(intent),
        repo_root=brain.repo_root,
        repository_identity=brain._repository_identity(),
        brain_epoch=BRAIN_EPOCH, actor=brain.actor,
        protected_paths=_policy_on(PROTECTED_POLICY_KEY),
        decision_mode=brain_delegation.decision_mode())
    if created:
        brain.service.notifier.notify(decision)
    return {"status": brain_delegation.decision_status(brain.graph, decision),
            "decision_id": decision.id}


def open_goal_grant(brain, intent) -> str | None:
    """Offer delegation when the new goal names exact repository work."""
    from .brain import BrainError
    try:
        idea_ids, mission_ids = delegation_targets(brain, intent)
    except BrainError as exc:
        if exc.code == "brain.delegation.exact_ideas_required":
            return None
        raise
    return open_grant(brain, intent, idea_ids, mission_ids)["decision_id"]


def owner_idea_heads(brain) -> list:
    """Current heads of every Idea family the owner queued into the
    Brain's repository, whatever their status: a queued head waits, a
    planning head is being claimed, and the Mission born from either
    stays inside the goal until the family retires. The owner is the
    person who answered the repository grant; before that answer the
    cohort is empty, so nothing is adopted on a promise."""
    intent = brain._active_intent_node()
    decision, grant = (_grant_status(brain, intent)
                       if intent is not None else (None, "none"))
    owner = brain_delegation._answer_owner(
        brain_delegation._owner_answer(brain.graph, decision,
                                       actor=brain.actor)
        if decision is not None and grant == "authorized" else None)
    if owner is None:
        return []
    # The answered card fixes what this cohort may hold; the policy only
    # shapes the next card, never an existing grant.
    adopt_all = ((getattr(decision, "payload", None) or {}).get("scope_kind")
                 == brain_delegation.SCOPE_REPOSITORY_ALL)

    same_repository = getattr(brain, "_same_repository", None)

    def in_repo(root) -> bool:
        if not root:
            return False
        if same_repository is None:
            return str(root) == str(brain.repo_root)
        return bool(same_repository(root))
    from .storage.projections import idea_live_families
    families = idea_live_families(brain.graph)
    graph = families if families is not None else brain.graph
    if families is not None:
        rows = sorted((node for node in families.nodes.values()
                       if in_repo(node.payload.get('repository_root'))), key=lambda n: n.id)
    else:
        rows = [node for node in iter_select(brain.graph, 'Idea', newest_first=False)
                if in_repo(node.payload.get('repository_root'))]
    from .storage.read_batch import batch, prefetch_neighbors
    heads = []
    with batch(brain.graph):
        if families is None:
            # Two statements for every revision link, not two per family member:
            # with the live projection unverified these walks held the Brain
            # status read past two minutes (2026-10-31).
            prefetch_neighbors(brain.graph, rows, "supersedes")
        for node in rows:
            if (node is not None
                    and node.payload.get('status') not in ('retired', 'cancelled')
                    and (node.id in families.heads if families is not None
                         else not brain.graph.neighbors(
                             node.id, edge_type="supersedes", direction="in"))
                    and (_machine_queued_in_repo(graph, node, in_repo) if adopt_all
                         else brain_delegation.owner_queued(
                             graph, node, actor=brain.actor, owner=owner,
                             repo_root=brain.repo_root, repository_matches=in_repo))):
                heads.append(node)
    return heads


def _machine_queued_in_repo(graph, head, in_repo) -> bool:
    """A family whose root was queued into this repository by anyone named."""
    family = brain_delegation._idea_family_ids(graph, head)
    root = graph.get(min(family)) if family else None
    return (root is not None and root.type == "Idea"
            and bool(str(root.provenance.get("creator") or ""))
            and in_repo(brain_delegation._idea_repo_root(root)))


def named_goal_target_nodes(brain, intent) -> list:
    """Valid repository targets named by the owner's goal text."""
    from .storage.project_graph import nodes_by_id
    targets = []
    named_ids = brain._named_goal_target_ids(intent)
    known = nodes_by_id(brain.graph, named_ids)
    for node_id in named_ids:
        node = known.get(node_id)
        if (node is not None
                and node.type in {"Idea", "Conversation", "Mission"}
                and brain._node_in_repository(node)):
            targets.append(node)
    return targets


def _registered_repository(brain, target: str) -> dict:
    """The one registry row ``target`` names: its root, its slug, or a
    folder or repository name that is unique among registered repositories.
    The core keeps clones in numbered folders, so the repository name is the
    short name an owner types (2026-11-03)."""
    from .brain import BrainError
    registry = registry_for(brain)
    rows = [row for row in (registry.list() if registry is not None else [])
            if row.get("root")]
    wanted = target.strip().lower()
    try:
        wanted_root = (str(Path(target.strip()).expanduser().resolve())
                       if wanted else None)
    except (OSError, RuntimeError, ValueError):
        wanted_root = None
    matches = [
        row for row in rows
        if wanted and (
            str(Path(str(row["root"])).resolve()) == wanted_root
            or str(row.get("slug") or "").lower() == wanted
            or str(row.get("slug") or "").lower().rpartition("/")[2] == wanted
            or Path(str(row["root"])).name.lower() == wanted)]
    names = [str(row.get("slug") or row["root"]) for row in matches or rows]
    if not matches:
        raise BrainError("brain.repository_unknown",
                         {"target": target, "known": names})
    if len(matches) > 1:
        raise BrainError("brain.repository_ambiguous",
                         {"target": target, "candidates": names})
    return matches[0]


def assign_repository(brain, target: str) -> dict:
    """The /repo command: point this Brain at another registered repository.

    The move is durable (an Event the runtime reads at start) and immediate
    (this generation's root, senses, and provider threads reset in place, so
    the next tick observes the new repository). Goals stay where they were
    set: the new repository's own standing goal, if any, is what the Brain
    finds next, and the old one waits untouched until the Brain is pointed
    back. Unknown or ambiguous names refuse; nothing moves on a guess.
    """
    from .brain import BrainError
    row = _registered_repository(brain, target)
    root = str(Path(str(row["root"])).resolve())
    if not Path(root).is_dir():
        raise BrainError("brain.repository_unavailable", root)
    previous, label = brain.repo_root, str(row.get("slug") or root)
    result = {"classification": "repository_assignment", "target": target,
              "repository": label, "repo_root": root,
              "previous_repo_root": previous, "changed": root != previous}
    if root == previous:
        return result
    goal = brain.standing_intent()
    event = brain._event(ASSIGNMENT_EVENT, {
        "repo_root": root, "previous_repo_root": previous,
        "previous_goal_id": goal["id"] if goal else None,
        "target": target, "repository": label,
        "report": f"Brain moved to {label}.",
    })
    brain.repo_root = root
    brain._brain_senses = None
    brain._session_threads.clear()
    brain._queued_count_cache = None
    brain._repository_refreshed_at = None
    return {**result, "event_id": event.id}


def assigned_repository(graph, default) -> str:
    """The root the newest /repo command assigned, while it still exists;
    otherwise ``default`` (the process environment). Never raises: the
    runtime must start even when the graph cannot answer."""
    try:
        for event in graph.events_matching(kind=ASSIGNMENT_EVENT, limit=1):
            root = str(event.payload.get("repo_root") or "")
            if root and Path(root).is_dir():
                return root
    except Exception:
        pass
    return str(Path(default).resolve())


def delegation_targets(brain, intent) -> tuple[list[str], list[str]]:
    """Exact in-repository Ideas and Missions the Goal names, or refuse.

    A repository-scoped goal names nothing: its grant is the repository.
    """
    if scope_kind(intent) != brain_delegation.SCOPE_EXACT:
        return [], []
    targets = [brain.graph.get(i) for i in brain._named_goal_target_ids(intent)]
    if not targets or any(
            node is None or node.type not in {"Idea", "Mission"}
            or not brain._node_in_repository(node)
            for node in targets):
        from .brain import BrainError
        raise BrainError(
            "brain.delegation.exact_ideas_required",
            [node.id for node in targets if node is not None])
    return ([node.id for node in targets if node.type == "Idea"],
            [node.id for node in targets if node.type == "Mission"])


def mission_state(brain, mission_id: str) -> str | None:
    """The workflow state of one mission: the service's authoritative row
    when it has one, else the graph head's recorded state."""
    rows = getattr(brain.service, "_maybe_mission_row", None)
    if callable(rows):
        row = rows(mission_id)
        if row is not None and row.get("state"):
            return str(row["state"])
    head = brain.graph.head_of(mission_id)
    return str(head.payload.get("state") or "") or None if head else None


def hold_released(state: str | None) -> bool:
    """A hold ends when the mission it waits for is final or stuck: merged,
    satisfied, cancelled, or failed and parked. An active or resting mission
    keeps the hold."""
    from .transitions import FINAL_STATES, STUCK_STATES
    return state in FINAL_STATES or state in STUCK_STATES


def active_holds(brain) -> list[dict]:
    """The newest hold per Idea family whose Idea is still queued: what
    the Brain is deliberately not planning yet, and whether the mission it
    waits for has settled (released holds stay listed so the next tick
    plans the idea instead of forgetting it)."""
    rows, seen = [], set()
    for event in brain.graph.events_matching(kind=HOLD_EVENT, limit=200):
        payload = event.payload
        if not brain._same_repository(payload.get("repo_root")):
            continue
        idea = brain.graph.get(str(payload.get("idea_id") or ""))
        head = brain.graph.head_of(idea.id) if idea is not None else None
        if head is None or head.payload.get("status") != "queued":
            continue
        family = brain._idea_family_ids(head)
        if family & seen:
            continue
        seen |= family
        state = mission_state(brain, str(payload.get("until_mission_id") or ""))
        rows.append({
            "idea_id": head.id, "hold_event_id": event.id,
            "until_mission_id": payload.get("until_mission_id"),
            "mission_state": state, "released": hold_released(state),
            "reason": str(payload.get("reason") or "")[:500],
            "idea_text": str(head.payload.get("text") or "")[:240],
        })
    return rows


def held_idea(brain, idea_id: str) -> dict | None:
    """The unreleased hold covering ``idea_id``'s family, if any."""
    idea = brain.graph.get(str(idea_id or ""))
    family = brain._idea_family_ids(idea) if idea is not None else set()
    for row in active_holds(brain):
        if row["idea_id"] in family and not row["released"]:
            return row
    return None


def hold_effect(brain, target: dict) -> dict:
    """The hold action: this owner idea waits for a named in-flight mission
    in the same repository. Records one Event; a second hold on the same
    pair is a no-op. Refuses a foreign or missing target. A mission that has
    already settled leaves nothing to wait for: the hold is recorded already
    released, so the next tick's state says so and plans the idea (a refusal
    changed no progress key, and the Brain idled on a queued owner idea:
    chain test, 2026-09-07)."""
    from .brain import BrainError
    idea = brain.graph.get(str(target.get("idea_id") or ""))
    mission = brain.graph.get(str(target.get("until_mission_id") or ""))
    for node in (idea, mission):
        if (node is None or node.type not in {"Idea", "Mission"}
                or not brain._node_in_repository(node)):
            raise BrainError("brain.hold_target_invalid", dict(target))
    if idea.type != "Idea" or mission.type != "Mission":
        raise BrainError("brain.hold_target_invalid", dict(target))
    state = mission_state(brain, mission.id)
    released = hold_released(state)
    status = "released" if released else "held"
    family = brain._idea_family_ids(idea)
    for row in active_holds(brain):
        if row["idea_id"] in family and row["until_mission_id"] == mission.id:
            return {"status": status, "event_id": row["hold_event_id"],
                    "until_mission_id": mission.id, "repeated": True}
    reason = str(target.get("reason") or "").strip()[:500]
    # Name the mission by the idea it builds (typed reader, not a raw
    # mission-field read): that is the phrase the owner recognizes.
    origin = resolve_origin_idea(brain.graph, mission)
    label = (str(origin.payload.get("text") or "")[:80]
             if origin is not None else mission.id)
    text = str(idea.payload.get("text") or "")[:80]
    if released:
        report = (f"\u201c{text}\u201d names \u201c{label}\u201d, which has "
                  f"already settled ({state}): nothing to wait for. Plan it.")
    else:
        report = (f"Holding \u201c{text}\u201d until \u201c{label}\u201d settles"
                  + (f": {reason}" if reason else "."))
    event = brain._event(HOLD_EVENT, {
        "repo_root": brain.repo_root, "idea_id": idea.id,
        "until_mission_id": mission.id, "mission_state": state,
        "released": released, "reason": reason, "report": report,
    })
    return {"status": status, "event_id": event.id, "report": report,
            "until_mission_id": mission.id, "repeated": False}


def successor_missions(graph, mission_ids: set[str]) -> set[str]:
    """Missions that supersede any of ``mission_ids``, transitively. A
    REVISED planning reply after a review block creates a successor that no
    plan_queued action names; it inherits its predecessor's place in the
    goal's scope. Found live 2026-09-08: the Brain could not see the retry
    mission's readiness and never proposed its approval."""
    found: set[str] = set()
    frontier = list(mission_ids)
    while frontier:
        for _, node in graph.neighbors(
                frontier.pop(), edge_type="supersedes", direction="in"):
            if (node.type == "Mission" and node.id not in found
                    and node.id not in mission_ids):
                found.add(node.id)
                frontier.append(node.id)
    return found


def effect_report(result: object) -> str | None:
    """An effect's own one-line report, when it wrote one (a hold says what
    it is waiting for); None lets the caller fall back to a generic line."""
    return (str(result.get("report") or "")[:500] or None
            if isinstance(result, Mapping) else None)


def plain_effect(brain, action: str, target: dict, trust_provenance=None) -> dict:
    """Effects with no execution of their own: answer a card, hold an idea,
    or report."""
    if action == "answer_decision":
        return brain.service.answer_decision(
            decision_id=target["decision_id"], choice=target["choice"],
            approver=brain.actor)
    if action == "hold":
        return hold_effect(brain, target)
    if action == 'land':
        from .brain_maintenance import land_kwargs
        return brain.service.merge_delivered(target['mission_id'], delegated_by=brain.actor,
            **land_kwargs((trust_provenance or {}).get('goal_delegation')))
    return {"message": target["message"]}


def registry_for(brain):
    """The repository registry beside the Brain's service, or None for a
    service without one (narrow doubles)."""
    root = getattr(brain.service, "state_root", None)
    if not root:
        return None
    from .repositories import RepositoryRegistry
    return RepositoryRegistry(root)


def repository_label(brain) -> str | None:
    """The registry slug for the Brain's root, or None; never raises."""
    try:
        registry = registry_for(brain)
        for row in (registry.list() if registry is not None else []):
            root = str(Path(str(row.get("root") or "")).resolve())
            if root == brain.repo_root:
                return row.get("slug") or None
    except Exception:
        return None
    return None


def refresh_repository_view(brain, *, now: float | None = None) -> dict:
    """Bring the checkout the Brain senses up to origin's default branch
    before it observes, so a merge it shepherded itself is visible on the
    next tick instead of a stale tree it then describes to the planner
    ("there is no web app on main", 2026-09-05, while main had one).

    Uses the registry's own submission-base refresh: bounded origin I/O,
    fast-forward only, unregistered roots untouched. Rate-limited per
    Brain; a failure is recorded on the view, never raised into the tick.
    """
    now = time.monotonic() if now is None else now
    last = getattr(brain, "_repository_refreshed_at", None)
    if last is not None and now - last < REPOSITORY_REFRESH_SECONDS:
        return brain._repository_view
    registry = registry_for(brain)
    view: dict = {"refreshed": False, "staleness_unknown": True}
    if registry is not None:
        try:
            view = dict(registry.observe_submission_base(brain.repo_root))
        except Exception as exc:  # origin unreachable, diverged, unreadable
            view = {"refreshed": False, "staleness_unknown": True,
                    "error": f"{type(exc).__name__}: {str(exc)[:200]}"}
    brain._repository_refreshed_at = now
    brain._repository_view = view
    return view


def owner_question_cards(brain, conversation_id: str | None = None) -> list:
    """Needs You cards this Brain opened for planner questions it may not
    answer, newest first: open and answered alike, optionally for one
    Conversation revision (a card is asked once per revision, dismissed or
    not, so a dismissal is never nagged)."""
    filters = {'kind': OWNER_QUESTION_KIND, 'repo_root': brain.repo_root}
    if conversation_id is not None:
        filters['conversation_id'] = conversation_id
    cards = list(iter_select(brain.graph, 'Decision', payload=filters))
    return [card for card in cards if card is not None and (
        conversation_id is None
        or card.payload.get("conversation_id") == conversation_id)]


def card_open(brain, card) -> bool:
    return not brain.graph.neighbors(
        card.id, edge_type="answers", direction="in")


def raise_owner_question(brain, conversation, idea, *, round_no: int,
                         batch: str) -> None:
    """Open one Needs You card (and its push notification) for a planner
    question past the Brain's answer budget, once per Conversation revision.
    Sense reads in a read-only snapshot, so the card is written after it."""
    from .brain_tools import after_snapshot
    after_snapshot(lambda: _raise_owner_question(brain, conversation, idea, round_no=round_no, batch=batch))


def _raise_owner_question(brain, conversation, idea, *, round_no: int, batch: str) -> None:
    if owner_question_cards(brain, conversation.id):
        return
    text = str(idea.payload.get("text") or "").strip()[:80]
    decision = brain.graph.put_node("Decision", {
        "kind": OWNER_QUESTION_KIND, "repo_root": brain.repo_root,
        "idea_id": idea.id, "conversation_id": conversation.id,
        "title": "The planner needs you",
        "question": (
            f"The planner asked again about \u201c{text}\u201d after the Brain "
            f"answered {round_no - 1} rounds. Open Work, answer the planner "
            "there, or dismiss this card to leave the idea waiting."),
        "why_now": ("The Brain's answer budget for this idea is used up; "
                    "only you can answer now."),
        "options": ["dismiss"], "option_labels": {"dismiss": "Dismiss"},
        "question_batch": batch[:2000], "round": round_no,
    }, {"creator": brain.actor})
    brain.graph.put_edge(decision.id, idea.id, "decides")
    brain.service.notifier.notify(decision)


def settle_owner_questions(brain) -> None:
    """Withdraw open cards whose question is no longer waiting: answered,
    superseded by a newer revision, or the idea retired or re-queued.
    Sense reads in a read-only snapshot, so each withdrawal is written after
    it and rechecks the card first."""
    from .brain_tools import after_snapshot
    for card in owner_question_cards(brain):
        if card_open(brain, card):
            after_snapshot(lambda card=card: _withdraw_settled(brain, card))


def _withdraw_settled(brain, card) -> None:
    if not card_open(brain, card):
        return
    conversation = brain.graph.get(
        str(card.payload.get("conversation_id") or ""))
    batch, _idea = brain_delegation.answerable_conversation(
        brain.graph, conversation)
    if batch is None:
        answer = brain.graph.put_node(
            "Answer", {"choice": "withdrawn", "approver": brain.actor},
            {"creator": brain.actor})
        brain.graph.put_edge(answer.id, card.id, "answers")


def planning_questions(brain, scope: dict) -> list[dict]:
    """Planner question batches waiting on an answer for Ideas inside the
    goal: what the Brain must see before it can answer on the owner's
    behalf. Deterministic rows, so a new batch moves the progress digest.

    Called once per operator observation, so it also refreshes the
    repository view first (brain.py sits at its size ceiling; the call
    belongs in ``sense()`` once that file has room)."""
    refresh_repository_view(brain)
    settle_owner_questions(brain)
    from .storage.brain_planning import unanswered_conversations
    rows = unanswered_conversations(brain.graph)
    found = []
    for conversation in rows:
        if len(found) >= PLANNING_QUESTION_ROWS:
            break
        batch, idea = brain_delegation.answerable_conversation(
            brain.graph, conversation)
        if (batch is None
                or not (brain._idea_family_ids(idea) & scope["ideas"])):
            continue
        round_no = brain_delegation.planning_round(conversation)
        answerable = round_no <= brain_delegation.PLANNING_ANSWER_ROUNDS
        if not answerable:
            raise_owner_question(brain, conversation, idea,
                                 round_no=round_no, batch=batch)
        found.append({
            "conversation_id": conversation.id, "idea_id": idea.id,
            "engine": conversation.payload.get("engine"),
            "idea_text": str(idea.payload.get("text") or "")[:1200],
            "question_batch": batch[:4000], "round": round_no,
            "answerable": answerable,
        })
    return found


ANSWER_GUIDANCE = (
    "state.planning_questions lists planning conversations in your "
    "assignment where the planner asked clarifying questions and nobody has "
    "answered: answer them yourself with action reply (target "
    "conversation_id and message). Answer every numbered question, choose "
    "the smallest safe reading of the idea and the repository (local only, "
    "standard library, read-only data, no new services or dependencies "
    "unless the idea asks), never widen scope beyond the idea, and end with "
    "\"everything else stands.\" A row with answerable false is past the "
    "answer budget (the planner asked again after three answers): do not "
    "reply; a Needs You card has already been opened for the owner, so "
    "report that and move on.\n"
    "Never attach a product_gate block to plan_queued or submit_idea under "
    "this assignment: leave it null. The repository grant is the owner "
    "authority; the product gate is for Agent OS's own product surface.\n"
    "state.holds lists ideas you are deliberately not planning yet. When a "
    "queued idea plainly builds on work still in flight in this repository "
    "(a mission not yet merged that it names or needs), propose action hold "
    "(target idea_id, until_mission_id, reason) instead of plan_queued; "
    "planning that idea is refused until the mission settles. A row with "
    "released true means the mission settled: plan the idea now.\n"
    "A hold names a mission that has not settled. A FAILED, MERGED, or "
    "CANCELLED mission is settled: nothing waits on it, and its candidate "
    "is not awaiting review. When the owner queues an idea that repeats a "
    "failed build's outcome, that is the owner's decision to try again: "
    "plan it; do not hold it and do not report the old failure.\n")


def mark_planning_answer(proposal: dict, context: dict) -> dict:
    """A harness-observed fact, never a model label: the reply answers the
    planner's open question batch, so trust classifies it as one."""
    if context.get("planning_question_open") is True:
        return {**proposal, "planning_answer": True}
    return proposal


def planning_answer_context(brain, proposal: dict, extra=None) -> dict:
    """The trust context seed: the caller's extra facts plus, for a reply,
    harness facts about the Conversation it targets: whether the planner's
    question batch is open, and which Idea it belongs to."""
    context = dict(extra or {})
    target = proposal.get("target") or {}
    conversation_id = target.get("conversation_id")
    if proposal.get("action") != "reply" or not conversation_id \
            or proposal.get("mission_id"):
        return context
    conversation = brain.graph.get(str(conversation_id))
    batch = brain_delegation.open_question_batch(brain.graph, conversation)
    idea = resolve_conversation_idea(brain.graph, conversation)
    round_no = brain_delegation.planning_round(conversation)
    context.update({
        "conversation_id": str(conversation_id), "planning_round": round_no,
        "planning_question_open": (
            batch is not None
            and round_no <= brain_delegation.PLANNING_ANSWER_ROUNDS)})
    if idea is not None and idea.type == "Idea":
        context.update({
            "idea_id": idea.id, "idea_status": idea.payload.get("status"),
            "idea_in_repository": brain._node_in_repository(idea)})
    return context


def reply_effect(brain, target: dict, trust_provenance: Mapping) -> dict:
    """Execute a reply. A delegated planning answer goes out as a durable
    reply job, the same shape the cockpit's own reply takes: the row
    survives a restart and the Brain tick never blocks on an Oracle turn.
    Any other reply (a spec correction, an owner-carded reply) and every
    reply without a job registry runs inline as before."""
    from . import brain_scope_narrowing
    from .gate_reissue import NO_NEW_CRITERIA
    if brain_scope_narrowing.is_binding(trust_provenance.get('goal_delegation')):
        return brain_scope_narrowing.submit(brain, target, trust_provenance)
    message = target["message"]
    binding = trust_provenance.get('goal_delegation')
    if (trust_provenance.get('action_class') == brain_trust.CLASS_CORRECTIVE_REPLY
            and isinstance(binding, Mapping) and binding.get('mission_state') == 'DRAFT_READY'
            and NO_NEW_CRITERIA not in message):
        message = f'{message}\n\n{NO_NEW_CRITERIA}'
    controls = {key: target[key] for key in ('amendments', 'expected_conversation_id') if key in target}
    from .brain_maintenance import is_binding
    maintenance = is_binding(trust_provenance.get('goal_delegation'))
    if (brain.jobs is None or (not controls and not maintenance and trust_provenance.get("action_class")
            != brain_trust.CLASS_PLANNING_ANSWER)):
        return brain.service.reply(
            conversation_id=target["conversation_id"],
            message=message, actor=brain.actor, **controls)
    conversation = brain.graph.head_of(str(target["conversation_id"]))
    state_root = getattr(brain.service, "state_root", None)
    request = {"conversation_id": conversation.id,
               "message": str(message), "actor": brain.actor, **controls}
    job_id = brain.jobs.submit(
        kind="reply", request=request,
        meta={**request, "source_kind": "operator_brain",
              "engine": str(conversation.payload.get("engine") or "codex")},
        stream_dir=(Path(state_root) / "oracle-streams"
                    if state_root else None))
    return {"job_id": job_id, "status": "queued"}


def effect_refusal(brain, action: str, target: dict, grant):
    """Rebuild a delegated planning, answer, cancel, landing or delivery retry
    binding right before the effect; None when it still holds or none is
    involved."""
    from .brain import BRAIN_EPOCH
    from . import brain_scope_narrowing
    if brain_scope_narrowing.is_binding(grant):
        if action != 'reply':
            return brain_delegation.DelegationError('brain.scope_narrowing.action_mismatch')
        try:
            brain_scope_narrowing.require(brain.service, grant, target)
        except (brain_delegation.DelegationError, brain_scope_narrowing.ServiceError,
                brain_scope_narrowing.GraphError) as error:
            return error
        return None
    from .brain_maintenance import is_binding, require
    if is_binding(grant):
        try:
            require(brain.service, grant, mission_id=grant['mission_id'], action=action, target=target)
        except brain_delegation.DelegationError as error:
            return error
        return None
    if action == "plan_queued":
        hold = held_idea(brain, str(target.get("idea_id") or ""))
        if hold is not None:
            # The Brain's own hold: planning waits for the named mission.
            return brain_delegation.DelegationError("brain.idea_held", hold)
    if not isinstance(grant, Mapping) or action not in {
            "plan_queued", "reply", "cancel", "land", "retry_delivery"}:
        return None
    try:
        if action in brain_delegation.DEPLOY_STATES:
            if grant.get("action_class") != brain_trust.CLASS_DEPLOY_ADJACENT:
                return None
            brain_delegation.require_deploy(
                brain.graph, delegation=grant, action=action,
                mission_id=str(target.get("mission_id") or ""),
                repository_identity=brain._repository_identity(),
                brain_epoch=BRAIN_EPOCH, actor=brain.actor)
        elif action == "cancel":
            if grant.get("action_class") != brain_trust.CLASS_CANCEL_SUPERSEDE:
                return None
            brain_delegation.require_cancel(
                brain.graph, delegation=grant, mission_id=str(target.get("mission_id") or ""),
                target=target, repository_identity=brain._repository_identity(),
                brain_epoch=BRAIN_EPOCH, actor=brain.actor)
        elif action == "reply":
            brain_delegation.require_planning_answer(
                brain.graph, delegation=grant,
                conversation_id=str(target.get("conversation_id") or ""),
                message=str(target.get("message") or ""),
                repository_identity=brain._repository_identity(),
                brain_epoch=BRAIN_EPOCH, actor=brain.actor)
        else:
            idea = brain.graph.get(str(target.get("idea_id") or ""))
            from .brain_planning import phase_values
            brain_delegation.require_plan_queued(
                brain.graph, delegation=grant,
                idea_id=str(target.get("idea_id") or ""),
                engine=str(target.get("engine") or ""),
                idea_in_repository=bool(
                    idea and brain._node_in_repository(idea)),
                repository_identity=brain._repository_identity(),
                brain_epoch=BRAIN_EPOCH, actor=brain.actor, **phase_values(target))
    except brain_delegation.DelegationError as exc:
        return exc
    return None


def classify(brain, proposal, affected_paths):
    """brain_trust.classify_action, except that Agent OS's protected files
    keep the action's own class when the goal's answered repository grant
    covers them (owner ruling 2026-11-04). Each permission check and its
    audit still requires that recorded consent on the grant card."""
    classification = brain_trust.classify_action(proposal, affected_paths=affected_paths)
    if classification.affected_enforcement_paths and protected_paths_granted(brain):
        return brain_trust.classify_action(proposal)
    return classification


def protected_paths_granted(brain) -> bool:
    intent = brain._active_intent_node()
    if not is_repo_scoped(intent):
        return False
    decision, grant = _grant_status(brain, intent)
    return grant == "authorized" and brain_delegation.protected_paths_granted(decision.payload)


#: What each class lets the Brain do without an owner card when its own
#: checks pass. A sensed fact, not authority: every effect still rebuilds its
#: binding from the answered card.
GRANT_CLASS_MEANINGS = {
    "mission_approval": "approve a ready spec the goal produced",
    "plan_queued": "plan a queued Idea of this repository",
    "planning_answer": "answer a planner's clarifying question",
    "planning_retry": "retry a settled planning job, at most twice",
    "derived_idea": "queue an evidence-bound follow-up Idea within the goal's budget",
    "retry": "retry_run or retry_pipeline that a recovery diagnosis proposed, inside its budget",
    "corrective_reply": ("reply to a Build's planning conversation to correct it: a waiting "
                         "spec, a failed Build, or under the autonomous mode a Build its "
                         "merge gate blocked, at most four per Idea. The reply yields a "
                         "superseding Build, the way forward once a Build's delivery "
                         "attempt is recorded"),
    "cancel_supersede": ("cancel a Build that a newer or merged Build of the same Work "
                         "replaced; name the replacement in superseded_by"),
    "deploy_adjacent": ("land a DRAFT_READY Build that has no recorded delivery attempt, "
                        "or retry_delivery for a FAILED, RECOVERY_REQUIRED or WAITING one; "
                        "the merge gate still decides. A land refused with "
                        "delivery_attempt_already_recorded needs a corrective_reply, not "
                        "the owner"),
}
MAIN_SINCE_STATES = ("FAILED", "DRAFT_READY", "RECOVERY_REQUIRED")
MAIN_SINCE_LIMIT = 8


def grant_facts(brain, intent) -> dict | None:
    """What the answered Autopilot card lets the Brain do without an owner
    card, narrowed by the live settings. On 2026-11-06 the Brain named the
    next step for gate-blocked Builds its grant covered, then only reported."""
    if not is_repo_scoped(intent):
        return None
    decision, grant = _grant_status(brain, intent)
    if decision is None or grant != "authorized":
        return {"status": grant}
    payload = decision.payload
    autonomous = (brain_delegation.autonomous_grant(payload)
                  and brain_delegation.decision_mode() == brain_delegation.AUTONOMOUS)
    classes = [value for value in payload.get("action_classes") or []
               if not brain_delegation.always_asks(value)
               and (autonomous or value not in brain_delegation.AUTONOMOUS_ACTION_CLASSES)]
    return {"status": "authorized", "decision_id": decision.id,
            "decision_mode": brain_delegation.AUTONOMOUS if autonomous else brain_delegation.SUPERVISED,
            "without_asking": {value: GRANT_CLASS_MEANINGS.get(value, value) for value in classes},
            "rule": "Propose these directly; anything else asks the owner."}


def mark_main_since(brain, rows) -> None:
    """Add the commits main gained since each stuck Build last changed, so a
    fix that landed for its failure is visible (2026-11-06: the Brain still
    waited for a host repair that had been on main for hours)."""
    import subprocess
    from datetime import datetime, timezone
    for row in rows:
        if not row.get("attention_worthy") or row.get("state") not in MAIN_SINCE_STATES:
            continue
        try:
            since = datetime.fromisoformat(str(row.get("updated_at") or "").replace("Z", "+00:00"))
            stamp = since.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            result = subprocess.run(
                ["/usr/bin/git", "-C", str(brain.repo_root), "log", "origin/main",
                 f"--since={stamp}", f"-n{MAIN_SINCE_LIMIT}", "--format=%h %s"],
                capture_output=True, text=True, timeout=10, check=True)
        except (ValueError, OSError, subprocess.SubprocessError):
            continue
        row["main_since_last_change"] = result.stdout.splitlines()


def _grant_status(brain, intent) -> tuple:
    """The repository grant Decision on this goal and its answer state.

    The newest answered card decides. An unanswered card only asks: it never
    hides a grant already answered (2026-11-01 to 11-04 an unanswered wider
    card hid the goal's authorized grant, so the Brain adopted no Idea), and
    a withdrawn card or one past its window counts for nothing.
    """
    pending = []
    for decision in brain_delegation._grant_decisions(brain.graph, goal_id=intent.id):
        if decision.payload.get("scope_kind") not in brain_delegation.REPOSITORY_SCOPES:
            continue
        choice = brain_delegation.answer_choice(brain.graph, decision)
        if choice is None:
            pending.append(decision)
        elif choice != brain_delegation.WITHDRAWN:
            return decision, brain_delegation.decision_status(brain.graph, decision)
    for decision in pending:
        if brain_delegation.card_refusal(decision) is None:
            return decision, "awaiting_human"
    return None, "none"


def enable(brain, previous: dict | None) -> dict:
    """Set the autopilot goal (reusing an active one) and open its grant.

    A paused autopilot goal is resumed by the owner, not replaced here. A
    declined card is asked again on a fresh goal, never re-surfaced.
    """
    from .brain import BRAIN_EPOCH, BrainError
    current = brain._intent_node()
    if (current is not None and is_repo_scoped(current)
            and brain._goal_lifecycle(current.id)["status"] == "paused"):
        raise BrainError("brain.autopilot_paused", current.id)
    intent = brain._active_intent_node()
    if (intent is None or not is_repo_scoped(intent)
            or _grant_status(brain, intent)[1] == "rejected"):
        brain._session_threads.clear()
        recorded = brain.service.record_memory(
            statement=AUTOPILOT_STATEMENT, repo_root=brain.repo_root,
            kind="constraint", detail="Current standing operator intent",
            tags=["operator-brain", "standing-intent",
                  f"brain-epoch-{BRAIN_EPOCH}", SCOPE_TAG],
            supersedes=previous["id"] if previous else None,
            actor=brain.actor)
        intent = brain.graph.require(recorded["id"])
        if previous is not None:
            brain._withdraw_goal_authorizations(
                previous["id"], reason="goal_superseded")
        brain._event("operator_brain.intent_replacement", {
            "repo_root": brain.repo_root,
            "previous_standing_intent": previous,
            "standing_intent": {"id": intent.id,
                                "statement": AUTOPILOT_STATEMENT},
            "report": "Autopilot enabled for this repository.",
        }, intent.id)
    return {
        "classification": "delegate_approvals", "command": "autopilot",
        **open_grant(brain, intent, [], []), "goal_id": intent.id,
        "standing_intent": {"id": intent.id,
                            "statement": AUTOPILOT_STATEMENT},
    }


def status(brain) -> dict:
    """The autopilot facts a product surface shows: grant state and repo.

    A status projection never raises: an unreadable graph reports the grant
    as ``unavailable`` so the rest of the Brain page still renders.
    """
    out = {"scope_kind": None, "goal_id": None, "decision_id": None,
           "grant": "none", "repo_root": brain.repo_root,
           "repository": repository_label(brain)}
    try:
        intent = brain._intent_node() if brain.role == "operator" else None
        if intent is not None:
            out["goal_id"] = intent.id
        if not is_repo_scoped(intent):
            return out
        lifecycle = brain._goal_lifecycle(intent.id)["status"]
        if lifecycle == "completed":
            return out
        decision, grant = _grant_status(brain, intent)
        out.update(scope_kind=SCOPE_KIND,
                   decision_id=decision.id if decision else None,
                   grant="paused" if lifecycle == "paused" else grant)
    except Exception:
        out["grant"] = "unavailable"
    return out
