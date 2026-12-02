#!/usr/bin/env python3
"""Read-only zero-touch report for one goal-delegated Operator Brain run.

Answers, from the graph alone, whether a delegated goal ran with zero owner
touches after the owner's single authorization and whether every mission the
goal covered reached MERGED:

    python3 tools/brain_zero_touch_report.py [--goal <goal_id>] [--json]

The report reads the PostgreSQL project graph that the state root selects;
nothing is written. Exit status: 0 = PASS, 1 = FAIL (any related owner
touch after the authorize Answer, a covered mission not MERGED, or a
derived audit failure) or no native graph to read, 2 = no authorized
delegation found.
Touch categories follow agentos/brain_canary.py's vocabulary: approvals,
ratifications, rescues, unknown, plus transitions, replies, and goal
commands for owner actions that leave no Answer. Actors agentos,
operator-brain, brain-assistant, brain_canary, brain_eval, oracle, and
policy:* are internal and are never touches.
"""

from __future__ import annotations

import sys

# Direct scripts must not expose tools/operator.py as stdlib operator.
if __package__ in (None, ""):
    sys.path.pop(0)

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from agentos.brain_delegation import (  # noqa: E402
    OWNER_CHANNELS, SCOPE_REPOSITORY, same_person)
from agentos.brain_canary import derived_ideas  # noqa: E402
from agentos.graph import GraphError  # noqa: E402

DELEGATION_KIND = "operator_brain.goal_delegation"
DELEGATION_CONTRACT = 2
ACTION_KIND = "operator_brain.action"
GOAL_COMMAND_KINDS = ("operator_brain.goal_lifecycle",
                      "operator_brain.intent_replacement")
AUTHORIZATION_KIND = "operator_brain.authorization"
RATIFICATION_KIND = "operator_brain.trust_ratification"
TRANSITION_KIND = "workflow.transition"
# The Oracle's own planning revisions are Conversation nodes created by
# "oracle"; they are the planner working, never an owner reply.
INTERNAL_ACTORS = frozenset({
    "agentos", "operator-brain", "brain-assistant", "brain_canary",
    "brain_eval", "oracle"})


def default_state_root() -> Path:
    return Path(os.environ.get("AGENTOS_STATE_ROOT")
                or Path.home() / ".local/state/agent-os-v1")


def open_native_graph(root: Path):
    """The PostgreSQL project graph that ``root`` selects, with its blob store.

    Settled planning jobs keep their results in blobs. A state root with no
    PostgreSQL configuration is refused: the SQLite graph is retired.
    """
    from agentos.storage.blobs import BlobStore
    from agentos.storage.database import StorageError
    from agentos.storage.runtime import open_graph, selected_config
    if selected_config(root) is None:
        raise StorageError(f"brain_zero_touch_report.native_graph_required:{root}")
    graph = open_graph(root)
    if getattr(graph, "blobs", None) is None:
        graph.blobs = BlobStore(Path(graph.runtime_config["blobs_dir"]))
    return graph


def _events(graph, kind: str) -> list:
    """Every Event of ``kind``, oldest id first."""
    return list(graph.iter_events(kind=kind))


def _neighbors(graph, node_id: str, edge_type: str, direction: str) -> list:
    """Asserted ``(edge, node)`` pairs; none for an id the graph lacks."""
    try:
        return graph.neighbors(node_id, edge_type=edge_type, direction=direction)
    except GraphError:
        return []


def acceptance_events(graph, goal_id) -> list[dict]:
    return [{"event_id": node.id, "at": node.created_at,
             "merge_commit": node.payload.get("merge_commit"),
             "signal": node.payload.get("signal")}
            for node in _events(graph, "operator_brain.goal_acceptance")
            if node.payload.get("standing_intent_id") == goal_id]


def _creator(node) -> str:
    return str(node.provenance.get("creator") or "")


def internal_actor(actor: str) -> bool:
    return actor in INTERNAL_ACTORS or actor.startswith("policy:")


def find_delegation(graph, goal_id: str | None):
    """The newest contract-2 delegation Decision (for ``goal_id`` if given)
    together with its single owner authorize Answer, or ``None``."""
    for node in graph.iter_type("Decision", payload={"kind": DELEGATION_KIND}):
        payload = node.payload
        if goal_id and payload.get("goal_id") != goal_id:
            continue
        if payload.get("delegation_contract_version") != DELEGATION_CONTRACT:
            continue
        answers = sorted((answer for _, answer in _neighbors(graph, node.id, "answers", "in")
                          if answer.type == "Answer"), key=lambda answer: answer.id)
        if len(answers) != 1:
            continue
        answer = answers[0]
        creator = _creator(answer)
        if (answer.payload.get("choice") != "authorize"
                or answer.payload.get("approver") != creator
                or answer.provenance.get("channel") not in OWNER_CHANNELS
                or not creator or internal_actor(creator)):
            continue
        return {"decision_id": node.id, "payload": payload,
                "answer_id": answer.id, "authorized_by": creator}
    return None


def supersedes_family(graph, node_type: str, seeds) -> set[str]:
    """All nodes of ``node_type`` joined to ``seeds`` by supersedes edges."""
    found, frontier = set(), list(seeds)
    while frontier:
        current = frontier.pop()
        if current in found:
            continue
        found.add(current)
        for direction in ("in", "out"):
            frontier.extend(other.id for _, other in _neighbors(
                graph, current, "supersedes", direction) if other.type == node_type)
    return found


def idea_family(graph, idea_ids) -> set[str]:
    return supersedes_family(graph, "Idea", idea_ids)


def planned_mission_id(graph, event_payload: dict) -> str | None:
    from agentos.storage.brain_planning import plan_result
    return plan_result(graph, event_payload.get("result"))


def owner_queued_ideas(graph, repo_root: str, owner: str) -> list[str]:
    """Idea heads in ``repo_root`` whose family ROOT the grant's owner
    created (the same rule the grant uses), whether or not the Brain has
    picked them up yet, so an ignored idea is reported, not hidden."""
    found = []
    for node in graph.iter_type("Idea", payload={"status": "queued"},
                                newest_first=False):
        root_path = str(node.payload.get("repository_root") or "")
        if root_path != repo_root or _neighbors(graph, node.id, "supersedes", "in"):
            continue
        family = sorted(supersedes_family(graph, "Idea", [node.id]))
        root = graph.get(family[0])
        if (root is not None and not internal_actor(_creator(root))
                and same_person(_creator(root), owner)):
            found.append(node.id)
    return found


def covered_missions(graph, delegation: dict) -> tuple[set[str], set[str]]:
    payload = delegation["payload"]
    seeds = [value for value in payload.get("idea_ids") or []
             if isinstance(value, str)]
    plan_events = [node.payload for node in _events(graph, ACTION_KIND)
                   if node.payload.get("action") == "plan_queued"
                   and node.payload.get("standing_intent_id") == payload.get("goal_id")
                   and node.payload.get("status") == "success"]
    if payload.get("scope_kind") == SCOPE_REPOSITORY:
        # Whatever the owner typed here, plus whatever the Brain planned
        # under this goal, is the cohort; an idea never picked up shows.
        seeds += owner_queued_ideas(graph, str(payload.get("repo_root") or ""),
                                    delegation["authorized_by"])
        seeds += [event["target"]["idea_id"] for event in plan_events
                  if isinstance(event.get("target"), dict)
                  and isinstance(event["target"].get("idea_id"), str)]
    ideas = idea_family(graph, seeds)
    missions = {value for value in payload.get("mission_ids") or []
                if isinstance(value, str)}
    for event in plan_events:
        target = event.get("target") or {}
        if isinstance(target, dict) and target.get("idea_id") in ideas:
            mission_id = planned_mission_id(graph, event)
            if mission_id:
                missions.add(mission_id)
    return ideas, missions


def covered_conversations(graph, *, missions: set[str], ideas: set[str]) -> set[str]:
    """Planning conversations of covered missions and ideas, with their
    whole revision chains (a reply is a new Conversation revision)."""
    seeds = set()
    for anchors, edge_type in ((missions, "proposes"), (ideas, "derived_from")):
        for anchor in anchors:
            seeds |= {node.id for _, node in _neighbors(graph, anchor, edge_type, "in")
                      if node.type == "Conversation"}
    return supersedes_family(graph, "Conversation", seeds)


def _decision_targets(graph, decision_id, decision_payload: dict):
    target = decision_payload.get("target") or {}
    mission_id = decision_payload.get("mission_id") or (
        target.get("mission_id") if isinstance(target, dict) else None)
    idea_id = decision_payload.get("idea_id") or (
        target.get("idea_id") if isinstance(target, dict) else None)
    if decision_id:
        for _, node in _neighbors(graph, decision_id, "decides", "out"):
            if node.type == "Mission" and not mission_id:
                mission_id = node.id
            elif node.type == "Idea" and not idea_id:
                idea_id = node.id
    return mission_id, idea_id


def touch_category(decision_payload: dict, creator: str, choice) -> str:
    kind = decision_payload.get("kind")
    if choice == "approve" and creator == "agentos" and "approve" in (
            decision_payload.get("options") or []):
        return "approvals"
    if (kind == AUTHORIZATION_KIND and choice == "authorize"
            and decision_payload.get("action") in {"approve", "gate_spec"}):
        return "approvals"
    if kind == RATIFICATION_KIND and choice in {"ratify", "reverse"}:
        return "ratifications"
    if kind == AUTHORIZATION_KIND and choice in {"authorize", "reject"}:
        return "rescues"
    return "unknown"


def _touch(*, at, actor, choice, category, related=True, foreign=False,
           answer_id=None, event_id=None, decision_id=None,
           decision_kind=None, decision_action=None, mission_id=None,
           idea_id=None) -> dict:
    return {
        "answer_id": answer_id, "event_id": event_id, "at": at,
        "actor": actor, "choice": choice, "decision_id": decision_id,
        "decision_kind": decision_kind, "decision_action": decision_action,
        "mission_id": mission_id, "idea_id": idea_id,
        "category": "foreign" if foreign else category,
        "related": related and not foreign, "actor_is_owner": not foreign,
    }


def foreign_actor(creator: str, owner: str | None) -> bool:
    """A non-internal actor who is not the person that authorized the
    grant: another principal's token, a stray legacy agent. Its actions are
    listed for the record but are not the owner's touches."""
    return bool(owner) and not same_person(creator, owner)


def owner_touches(graph, *, after_id: str, goal_id: str, ideas: set[str],
                  missions: set[str], owner: str | None = None) -> list[dict]:
    touches = []
    for answer in graph.iter_type("Answer", newest_first=False):
        if answer.id <= after_id:
            continue
        creator = _creator(answer)
        payload = answer.payload
        if internal_actor(creator) or payload.get("choice") == "withdrawn":
            continue
        foreign = foreign_actor(creator, owner)
        decision = max((node for _, node in _neighbors(graph, answer.id, "answers", "out")
                        if node.type == "Decision"),
                       key=lambda node: node.id, default=None)
        decision_payload = decision.payload if decision else {}
        mission_id, idea_id = _decision_targets(
            graph, decision.id if decision else None, decision_payload)
        related = bool(
            decision_payload.get("goal_id") == goal_id
            or decision_payload.get("standing_intent_id") == goal_id
            or (mission_id in missions) or (idea_id in ideas))
        touches.append(_touch(
            answer_id=answer.id, at=answer.created_at,
            actor=creator, choice=payload.get("choice"),
            decision_id=decision.id if decision else None,
            decision_kind=decision_payload.get("kind"),
            decision_action=decision_payload.get("action"),
            mission_id=mission_id, idea_id=idea_id,
            category=touch_category(
                decision_payload, _creator(decision) if decision else "",
                payload.get("choice")),
            related=related, foreign=foreign))
    return touches


def _mission_transitions(graph, missions: set[str]) -> dict[str, list]:
    """Each covered mission's ``workflow.transition`` Events, oldest first."""
    found: dict[str, list] = {mission_id: [] for mission_id in missions}
    for node in _events(graph, TRANSITION_KIND):
        mission_id = node.payload.get("mission")
        if mission_id in found:
            found[mission_id].append(node)
    return found


def silent_touches(graph, *, after_id: str, goal_id: str, missions: set[str],
                   conversations: set[str], owner: str | None = None,
                   ) -> list[dict]:
    """Owner actions that leave no Answer: a mission transition driven by a
    non-internal actor (CLI or API retry/start/cancel), a reply revision on a
    covered planning Conversation, and any goal command (pause, resume,
    complete, replace) recorded for this goal after the authorization."""
    touches = []
    moves = _mission_transitions(graph, missions)
    for mission_id in sorted(missions):
        for node in moves[mission_id]:
            if node.id <= after_id:
                continue
            payload = node.payload
            actor = str(payload.get("actor") or "")
            if actor and not internal_actor(actor):
                touches.append(_touch(
                    event_id=node.id, at=node.created_at, actor=actor,
                    choice=payload.get("trigger"),
                    decision_kind=TRANSITION_KIND,
                    decision_action=payload.get("state"),
                    mission_id=mission_id, category="transitions",
                    foreign=foreign_actor(actor, owner)))
    for conversation_id in sorted(conversations):
        node = graph.get(conversation_id)
        if node is None or node.id <= after_id:
            continue
        creator = _creator(node)
        if creator and not internal_actor(creator):
            touches.append(_touch(
                event_id=node.id, at=node.created_at, actor=creator,
                choice="reply", decision_kind="Conversation",
                decision_action="reply", category="replies",
                foreign=foreign_actor(creator, owner)))
    for kind in GOAL_COMMAND_KINDS:
        for node in _events(graph, kind):
            payload = node.payload
            if node.id <= after_id or goal_id not in (
                    payload.get("goal_id"), payload.get("standing_intent_id"),
                    payload.get("previous_intent_id")):
                continue
            # Goal commands reach the graph only through the owner's Brain
            # message route and are recorded under the Brain's own actor, so
            # they are the owner's by construction: never foreign.
            touches.append(_touch(
                event_id=node.id, at=node.created_at, actor=_creator(node),
                choice=payload.get("action") or kind, decision_kind=kind,
                decision_action=payload.get("action"),
                category="goal_commands"))
    return sorted(touches, key=lambda t: t["event_id"])


def brain_actions(graph, *, after_id: str, goal_id: str) -> list[dict]:
    actions = []
    for node in _events(graph, ACTION_KIND):
        payload = node.payload
        if node.id <= after_id or payload.get("standing_intent_id") not in (None, goal_id):
            continue
        grant = payload.get("goal_delegation") or {}
        target = payload.get("target") or {}
        actions.append({
            "event_id": node.id, "at": node.created_at,
            "action": payload.get("action"),
            "authorization_mode": payload.get("authorization_mode"),
            "status": payload.get("status"),
            "outcome": payload.get("outcome"),
            "mission_id": payload.get("mission_id") or (
                target.get("mission_id") if isinstance(target, dict) else None),
            "idea_id": target.get("idea_id") if isinstance(target, dict) else None,
            "grant_class": grant.get("action_class") if isinstance(grant, dict) else None,
            "error": payload.get("error"),
        })
    return actions


def transitions(graph, *, missions: set[str]) -> list[dict]:
    rows = []
    moves = _mission_transitions(graph, missions)
    for mission_id in sorted(missions):
        for node in moves[mission_id]:
            payload = node.payload
            rows.append({
                "mission_id": mission_id, "at": payload.get("at") or node.created_at,
                "prior_state": payload.get("prior_state"),
                "state": payload.get("state"), "trigger": payload.get("trigger"),
                "actor": payload.get("actor"),
            })
    return rows


def delivery(graph, mission_id: str) -> dict:
    """PR and merge facts: Mission -executed_as-> Run -delivered_as-> PR,
    then Receipt(effect=merge) -receipt_of-> PR."""
    out = {"pull_request": None, "merge_sha": None}
    for _, run in _neighbors(graph, mission_id, "executed_as", "out"):
        prs = sorted((node for _, node in _neighbors(graph, run.id, "delivered_as", "out")
                      if node.type == "PullRequest"), key=lambda node: node.id)
        for pr in prs:
            payload = pr.payload
            out["pull_request"] = {
                "number": payload.get("number"), "url": payload.get("url"),
                "head_commit": payload.get("head_commit")}
            merge = max((node for _, node in _neighbors(graph, pr.id, "receipt_of", "in")
                         if node.type == "Receipt" and node.payload.get("effect") == "merge"),
                        key=lambda node: node.id, default=None)
            if merge is not None:
                out["merge_sha"] = merge.payload.get("sha")
    return out


def family_root(graph, idea_id: str) -> str:
    """The oldest revision of an Idea family (supersedes edges point from
    newer to older)."""
    current = idea_id
    while True:
        older = [node.id for _, node in _neighbors(graph, current, "supersedes", "out")]
        if not older:
            return current
        current = min(older)


def mission_origin(graph, mission_id: str) -> str | None:
    """The Idea revision a mission was planned from, by its work binding."""
    node = graph.get(mission_id)
    payload = node.payload if node else {}
    binding = payload.get("work_binding") or {}
    for candidate in (binding.get("revision_id"),
                      str(binding.get("work_id") or "").removeprefix("idea-"),
                      payload.get("idea_id")):
        if isinstance(candidate, str) and candidate and graph.get(candidate):
            return candidate
    return None


def per_idea(graph, *, ideas: set[str], missions: set[str],
             touches: list[dict], outcomes: dict) -> list[dict]:
    """Score each Idea family on its own: its missions, their final states,
    and the related touches that name that family, so one idea's early
    touches never hide another idea's zero-touch merge."""
    families: dict[str, set[str]] = {}
    for idea in ideas:
        families.setdefault(family_root(graph, idea), set()).add(idea)
    origins = {mission: mission_origin(graph, mission) for mission in missions}
    rows = []
    for root, members in sorted(families.items()):
        own = {m for m, origin in origins.items() if origin in members}
        related = [t for t in touches if t["related"] and (
            t.get("idea_id") in members or t.get("mission_id") in own)]
        states = {m: (outcomes.get(m) or {}).get("final_state") for m in sorted(own)}
        merged = bool(own) and all(s == "MERGED" for s in states.values())
        node = graph.get(root)
        rows.append({
            "idea_id": root,
            "text": str((node.payload if node else {}).get("text") or "")[:80],
            "missions": sorted(own), "final_states": states,
            "related_touches": len(related),
            "verdict": ("PASS" if merged and not related
                        else "NO_MISSION" if not own else "FAIL"),
        })
    return rows


def chain_links(graph, repo_root: str, outcomes: dict) -> list[dict]:
    """Dependency-chain evidence: in planning order, whether each later
    mission was planned on a base that already contains the earlier
    mission's merge. Answered by git in the delegation's repository; a
    commit git cannot see is reported as unknown, never as chained."""
    ordered = sorted(outcomes)
    links = []
    for earlier, later in zip(ordered, ordered[1:]):
        node = graph.get(later)
        base = str(((node.payload if node else {}).get("repository") or {})
                   .get("base_commit") or "")
        merge = outcomes[earlier].get("merge_sha")
        verdict = "unknown"
        if base and merge and repo_root:
            probe = subprocess.run(
                ["git", "-C", repo_root, "merge-base", "--is-ancestor",
                 str(merge), base], capture_output=True, text=True)
            verdict = {0: "chained", 1: "unchained"}.get(
                probe.returncode, "unknown")
        links.append({"earlier": earlier, "later": later,
                      "merge_sha": merge, "base_commit": base or None,
                      "verdict": verdict})
    return links


def report(graph, goal_id: str | None = None, *,
           expect_ideas: int | None = None, chain: bool = False) -> dict:
    delegation = find_delegation(graph, goal_id)
    goal = delegation["payload"].get("goal_id") if delegation else goal_id
    derived = derived_ideas(graph, goal)
    audit_ok = all(row["audit"] == "ok" for row in derived)
    additions = {"derived_ideas": derived, "acceptance": acceptance_events(graph, goal)}
    if delegation is None:
        return {"status": "NO_DELEGATION" if audit_ok else "FAIL",
                "goal_id": goal, **additions}
    ideas, missions = covered_missions(graph, delegation)
    enough = expect_ideas is None or len(missions) >= expect_ideas
    ideas |= idea_family(graph, [row["idea_id"] for row in derived
                                if isinstance(row["idea_id"], str)])
    missions |= {mission["mission_id"] for row in derived for mission in row["missions"]}
    conversations = covered_conversations(graph, missions=missions, ideas=ideas)
    owner = delegation["authorized_by"]
    touches = owner_touches(graph, after_id=delegation["answer_id"],
                            goal_id=goal, ideas=ideas, missions=missions,
                            owner=owner)
    touches += silent_touches(
        graph, after_id=delegation["answer_id"], goal_id=goal,
        missions=missions, conversations=conversations, owner=owner)
    moves = transitions(graph, missions=missions)
    final = {}
    for row in moves:
        if row["state"]:
            final[row["mission_id"]] = row["state"]
    for mission_id in missions:
        if mission_id not in final:
            node = graph.get(mission_id)
            final[mission_id] = (node.payload.get("state")
                                 if node else None)
    outcomes = {mission_id: {"final_state": final.get(mission_id),
                             **delivery(graph, mission_id)}
                for mission_id in sorted(missions)}
    related = [touch for touch in touches if touch["related"]]
    merged = bool(missions) and all(
        value["final_state"] == "MERGED" for value in outcomes.values())
    links = chain_links(
        graph, str(delegation["payload"].get("repo_root") or ""), outcomes
    ) if chain else []
    chained = not chain or (bool(links) and all(
        link["verdict"] == "chained" for link in links))
    return {
        "status": ("PASS" if merged and not related and enough and audit_ok
                   and chained else "FAIL"),
        **additions,
        "scope_kind": delegation["payload"].get("scope_kind", "exact"),
        "expected_ideas": expect_ideas, "chain": links,
        "per_idea": per_idea(graph, ideas=ideas, missions=missions,
                             touches=touches, outcomes=outcomes),
        "goal_id": goal,
        "delegation": {k: v for k, v in delegation.items() if k != "payload"},
        "contract_version": delegation["payload"].get(
            "delegation_contract_version"),
        "idea_ids": sorted(ideas), "mission_ids": sorted(missions),
        "owner_touches": touches, "related_touch_count": len(related),
        "brain_actions": brain_actions(graph, after_id=delegation["answer_id"], goal_id=goal),
        "transitions": moves, "outcomes": outcomes,
    }


def render_derived(result: dict) -> list[str]:
    lines = ["derived ideas:"]
    for row in result["derived_ideas"]:
        missions = ", ".join(
            f"{mission['mission_id']}:{mission['final_state']}"
            for mission in row["missions"]) or "not recorded"
        lines.append(
            f"  {row['at']} idea={row['idea_id']} evidence={row['evidence_id']} "
            f"kind={row['evidence_kind']} grant={row['grant_decision_id']} "
            f"audit={row['audit']} missions={missions}")
    lines.append("acceptance:")
    for row in result["acceptance"]:
        lines.append(f"  {row['at']} {row['event_id']} "
                     f"merge_commit={row['merge_commit']} signal={row['signal']}")
    return lines


def render(result: dict) -> str:
    lines = [f"status: {result['status']}  goal: {result.get('goal_id')}"]
    if "delegation" not in result:
        return "\n".join(lines + render_derived(result))
    lines.append(f"scope: {result['scope_kind']}"
                 + (f"  expected ideas: {result['expected_ideas']}"
                    if result.get("expected_ideas") else ""))
    lines.append(
        f"delegation: {result['delegation']['decision_id']} authorized by "
        f"{result['delegation']['authorized_by']} (answer "
        f"{result['delegation']['answer_id']}, contract "
        f"{result['contract_version']})")
    lines.append(f"ideas: {', '.join(result['idea_ids']) or '-'}")
    lines.append(f"missions: {', '.join(result['mission_ids']) or '-'}")
    lines.append(f"owner touches after authorize: {len(result['owner_touches'])} "
                 f"(related: {result['related_touch_count']})")
    for touch in result["owner_touches"]:
        lines.append(
            f"  {touch['at']} {touch['actor']} {touch['choice']} -> "
            f"{touch['decision_kind']}/{touch['decision_action']} "
            f"[{touch['category']}"
            f"{'' if touch['related'] else ', not the owner' if touch['category'] == 'foreign' else ', unrelated'}]"
            f" mission={touch['mission_id']} idea={touch['idea_id']}")
    lines.append(f"brain actions: {len(result['brain_actions'])}")
    for action in result["brain_actions"]:
        lines.append(
            f"  {action['at']} {action['action']} "
            f"mode={action['authorization_mode']} status={action['status']}"
            f"{' grant=' + str(action['grant_class']) if action['grant_class'] else ''}"
            f" mission={action['mission_id']} idea={action['idea_id']}"
            f"{' error=' + str(action['error'])[:80] if action['error'] else ''}")
    lines.append("transitions:")
    for row in result["transitions"]:
        lines.append(
            f"  {row['at']} {row['mission_id']} {row['prior_state']} -> "
            f"{row['state']} ({row['trigger']}) actor={row['actor']}")
    lines.append("outcomes:")
    for mission_id, outcome in result["outcomes"].items():
        pr = outcome["pull_request"] or {}
        lines.append(
            f"  {mission_id}: {outcome['final_state']} pr={pr.get('url')} "
            f"merge={outcome['merge_sha']}")
    scored = result.get("per_idea") or []
    if scored:
        passed = sum(1 for row in scored if row["verdict"] == "PASS")
        lines.append(f"per idea ({passed} of {len(scored)} merged zero-touch):")
        for row in scored:
            states = ", ".join(f"{m[-6:]}={s}" for m, s in row["final_states"].items()) or "no mission"
            lines.append(
                f"  {row['idea_id']} \u201c{row['text'][:50]}\u201d: {states}; "
                f"related touches={row['related_touches']} -> {row['verdict']}")
    if result.get("chain"):
        lines.append("chain (each base must contain the earlier merge):")
        for link in result["chain"]:
            lines.append(
                f"  {link['earlier']} merge={str(link['merge_sha'])[:12]} -> "
                f"{link['later']} base={str(link['base_commit'])[:12]}: "
                f"{link['verdict']}")
    lines.extend(render_derived(result))
    return "\n".join(lines)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--state-root", type=Path, default=default_state_root())
    parser.add_argument("--graph", type=Path, default=None,
                        help="a graph path whose directory is the state root")
    parser.add_argument("--goal", default=None)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--expect-ideas", type=int, default=None,
                        help="fail unless at least this many covered "
                             "missions exist (guards a vacuous pass)")
    parser.add_argument("--chain", action="store_true",
                        help="fail unless every later mission was planned "
                             "on a base containing the earlier merge")
    args = parser.parse_args(argv)
    from agentos.storage.database import StorageError
    try:
        graph = open_native_graph(args.graph.parent if args.graph else args.state_root)
    except StorageError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    try:
        result = report(graph, args.goal, expect_ideas=args.expect_ideas,
                        chain=args.chain)
    finally:
        graph.close()
    print(json.dumps(result, indent=1) if args.json else render(result))
    if result["status"] == "PASS":
        return 0
    return 2 if result["status"] == "NO_DELEGATION" else 1


if __name__ == "__main__":
    sys.exit(main())
