"""Put approved missions a forced policy change stranded back up for approval.

A forced change to an authorizing policy key voids the live approval of
every APPROVED mission that has not started: its approval Answer binds the
old policy digest, so dispatch would refuse it as approval.policy_moved.
Each such mission gets an unchanged successor in SPEC_READY, proposed by a
new revision of the same conversation, with a fresh approval card issued under the new policy;
the original is cancelled as superseded by it. Nothing about the original's
own approval is rewritten.
"""

from __future__ import annotations

from typing import Any, Iterable

from . import approval_binding
from . import policy as policy_mod
from .mission import mission_digest


def with_requeued(result: dict, requeued: list[dict[str, str]]) -> dict:
    """A policy route's response, naming each re-queued pair when there is one."""
    return {**result, "requeued": requeued} if requeued else result


def requeue(service: Any, mission_ids: Iterable[str], *, policy_key: str,
            actor: str) -> list[dict[str, str]]:
    """Re-queue each still-stranded mission; return {mission_id, successor_id} pairs.

    Run after the policy change committed, so the new card binds the new
    policy. A mission that left APPROVED or gained a run meanwhile, or whose
    approval the change did not actually void, is left alone, so a repeat of
    the same change is a no-op.
    """
    current = str(policy_mod.version()["digest"])
    requeued = []
    for mission_id in mission_ids:
        row = service._maybe_mission_row(str(mission_id))
        if (row is None or row.get("state") != "APPROVED" or row.get("run_id")
                or not row.get("conversation_id") or not row.get("decision_id")):
            continue
        original = service.graph.require(row["mission_id"])
        payload = dict(original.payload)
        # A change that left the authorizing digest where it was (the same
        # value set again) voided nothing; the approval still stands.
        answer = service._delivery_approval(original.id, payload)
        if str((approval_binding.binding_of(answer) or {}).get("policy_digest") or "") == current:
            continue
        card = service.graph.require(row["decision_id"])
        digest = mission_digest(payload)
        approval = {
            **dict(card.payload),
            "why_now": (f"{actor} changed authorizing policy {policy_key}, which voided "
                        f"the approval of unchanged mission {original.id}; approve it again "
                        "under the new policy."),
            approval_binding.BINDING_FIELD: approval_binding.issue(digest),
        }
        bound = service.graph.require(str(row["conversation_id"]))
        with service.graph.transaction():
            # A new revision of the conversation proposes the copy. Binding
            # the copy to the revision that proposed the original would read
            # as a conflicting planner view on the native store.
            conversation = service.graph.put_node(
                "Conversation", dict(bound.payload),
                {"creator": actor, "requeued_from": original.id, "policy_key": policy_key})
            service.graph.put_edge(conversation.id, bound.id, "supersedes")
            conversation_id = conversation.id
            successor = service.graph.put_node(
                "Mission", payload,
                {"creator": actor, "conversation": conversation_id,
                 "requeued_from": original.id, "policy_key": policy_key})
            # This owner-requested copy is already the original's successor;
            # cancellation can close it out without an automatic respin.
            service.graph.put_edge(successor.id, original.id, "supersedes", method="policy_block")
            service.graph.put_edge(conversation_id, successor.id, "proposes")
            decision = service.graph.put_node(
                "Decision", approval,
                {"creator": "agentos", "requeued_from": original.id})
            service.graph.put_edge(decision.id, successor.id, "decides")
        service._absorb_planner_view({
            "conversation_id": conversation_id, "mission_id": successor.id,
            "decision_id": decision.id, "state": "SPEC_READY",
            "mission": payload, "mission_digest": digest,
        })
        service.cancel(original.id, superseded_by=successor.id, reason={
            "tag": "policy_block",
            "note": f"approval voided by a forced change to {policy_key}; re-queued as {successor.id}",
        })
        requeued.append({"mission_id": original.id, "successor_id": successor.id})
    return requeued
