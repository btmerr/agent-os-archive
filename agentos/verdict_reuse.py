"""Reuse a passed contained verification at the merge gate.

Verification proves a candidate tree before its pull request opens. The merge
gate composes that candidate onto current main and used to run the change's
whole selection again. Now it runs only:

- the checks verification left to it (deferred, over its cap, or never run);
- the checks that both the change and the base move select, because only
  those can see the two changes together;
- the checks the Build's own host proofs require the gate to run.

Everything else keeps verification's verdict. Reuse needs a passed
verification of the identical candidate tree. Without one the gate runs the
change's whole selection, as before. Every decision is recorded on the gate
receipt, so it can be audited and compared later.
"""

from __future__ import annotations

SCHEMA = "agentos.verdict-reuse.v1"
SELECTED_EVENT = "verification.test_impact_selected"


def check_module(check: str) -> str:
    """The test module (or command proof) a selected check belongs to."""
    check = str(check)
    return check if check.startswith("tools/") else check.split(".")[0]


def proved(check: str, covered) -> bool:
    """Whether verification ran this check, or its whole module, green."""
    return check in covered or check_module(check) in covered


def covered_checks(event: dict) -> set[str]:
    """Checks a passed verification ran, from its selection event.

    Only modules verification executed count: the ones the authored commands
    cover, the hermetic modules it added, and the groups of a gate fallback
    that passed. A fallback module left out of its shard counts when the
    authored command that runs it passed. Deferred modules are owed to the
    merge gate.
    """
    covered = {str(name) for name in event.get("covered_modules") or []}
    covered |= {str(name) for name in event.get("added_modules") or []}
    fallback = event.get("gate_fallback")
    if isinstance(fallback, dict) and fallback.get("passed") is True:
        groups = {row.get("label"): row for row in [*(fallback.get("shards") or []),
                                                    *(fallback.get("declared_cover") or [])]
                  if isinstance(row, dict)}
        for row in fallback.get("results") or []:
            if isinstance(row, dict) and row.get("status") == "passed":
                covered |= {str(name) for name in (groups.get(row.get("label")) or {}).get("checks") or []}
    return covered


def _ordered(nodes):
    return sorted(nodes, key=lambda node: (str(getattr(node, "created_at", "") or ""), node.id))


def verified_facts(graph, run_id: str, head_commit: str) -> dict | None:
    """The newest passed verification of ``head_commit`` by this run, or None.

    The selection event must name the same head and base as the Evidence, so
    an older event (or one recorded before events carried their head) never
    vouches for a newer verification.
    """
    try:
        evidence = [node for _, node in graph.neighbors(run_id, edge_type="produced", direction="out")
                    if node.type == "Evidence" and (node.provenance or {}).get("creator") == "agentos"
                    and node.payload.get("passed") is True and node.payload.get("head_commit") == head_commit
                    and node.payload.get("base_commit")]
        if not evidence:
            return None
        proof = _ordered(evidence)[-1]
        base = proof.payload["base_commit"]
        events = [node for node in graph.produced_events(run_id, kind=SELECTED_EVENT)
                  if node.payload.get("head_commit") == head_commit and node.payload.get("base_commit") == base]
    except Exception:
        return None  # unreadable facts reuse nothing; the gate runs everything
    if not events:
        return None
    event = _ordered(events)[-1]
    return {"head_commit": head_commit, "base_commit": base, "evidence_id": proof.id, "event_id": event.id,
            "covered": sorted(covered_checks(event.payload))}


def decide(*, candidate: str, candidate_tree: str | None, verified: dict | None,
           verified_tree: str | None, current_base: str, change_checks, base_checks,
           required=()) -> dict:
    """What the merge gate must run for this candidate, and why.

    ``change_checks`` is the change's selection against ``current_base``.
    ``base_checks`` is the selection of the base move from the verified base
    to ``current_base`` ([] when main did not move, None when it cannot be
    computed). ``required`` names checks the gate runs regardless.
    """
    change = list(dict.fromkeys(str(name) for name in change_checks))
    record = {"schema": SCHEMA, "candidate": candidate, "candidate_tree": candidate_tree,
              "verified_head": (verified or {}).get("head_commit"), "verified_tree": verified_tree,
              "verified_base": (verified or {}).get("base_commit"), "current_base": current_base,
              "verification_evidence": (verified or {}).get("evidence_id")}
    if verified is None:
        return {**record, "decision": "full_run", "reason": "no_passed_verification", "run": change}
    if not candidate_tree or candidate_tree != verified_tree:
        return {**record, "decision": "full_run", "reason": "candidate_tree_changed", "run": change}
    if base_checks is None:
        return {**record, "decision": "full_run", "reason": "base_move_selection_unavailable", "run": change}
    base = {str(name) for name in base_checks}
    base_modules = {check_module(name) for name in base}
    covered = set(verified.get("covered") or ())
    intersection = [name for name in change if name in base or check_module(name) in base_modules]
    unproved = [name for name in change if not proved(name, covered)]
    forced = {str(name) for name in required}
    owed = set(intersection) | set(unproved) | forced
    run = [name for name in change if name in owed] + sorted(forced - set(change))
    if not run:
        decision, reason = "reuse", "base_move_outside_change_checks" if base else "base_unchanged"
    else:
        decision, reason = "rerun_affected", "affected_or_unproved_checks"
    return {**record, "decision": decision, "reason": reason, "base_move_checks": sorted(base),
            "intersection": intersection, "unproved": unproved, "required": sorted(forced), "run": run}


def command_checks(commands) -> list[str] | None:
    """The test modules or proofs a list of authored commands runs.

    None when any command is not a plain named unittest or registered proof
    command: what it reaches is unknown, so its verdict is reused only for
    the identical tree on the identical base (``deliver._reverify_reuse``).
    """
    from .proof_stages import host_checks
    found = []
    for command in commands or ():
        names = host_checks(list(command))
        if not names:
            return None
        found.extend(names)
    return list(dict.fromkeys(found)) or None


def releasable(receipt: dict) -> bool:
    """A narrowed merge-gate receipt is never a release gate's cached proof."""
    if not isinstance(receipt, dict):
        return True
    if (receipt.get("mac_gate") or {}).get("blocking") is False:
        return False  # its Mac groups were skipped at merge time
    reuse = receipt.get("verdict_reuse")
    return not isinstance(reuse, dict) or reuse.get("decision") == "full_run"
