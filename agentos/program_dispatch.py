"""Program-level dispatch gating: which ready children of a Program may launch now.

agentos/program_admission.py asks this module, once per current Program
revision, whether an APPROVED child may launch. The answer comes from durable
facts alone, so asking twice on the same facts gives the same answer and
writes nothing:

- the reducer projection (agentos/program_reducer.py): a child whose
  dependencies have not all ended waits, and a FAILED or CANCELLED dependency
  holds only its transitive dependents;
- per-Program backpressure: at most ``max_active_children`` siblings in
  RUNNING, VERIFYING, REVIEWING or WAITING, and at most
  ``max_launches_per_window`` siblings that entered RUNNING inside the last
  ``window_seconds``. Ready children beyond either budget wait in the
  contract's ``integration_order``;
- pairwise conflicts with active siblings and children admitted ahead of it
  from agentos/program_conflicts.py, checked before a cap or window slot is
  reserved so a conflicting child holds no slot. A child is serialized only when its approved
  writable paths overlap an active sibling's, either child touches a
  protected admission prefix, either child's paths are empty, or the two
  dossiers share a proven impact fact. A dossier gap alone does not hold a
  child, and ``parallel_safe_with`` never bypasses a proven overlap.

Every reason names the children holding the slot or the evidence of the
conflict. The dispatch primitive (agentos/storage/service_launch.py) still
owns durability, idempotence, leases and reconciliation per mission; this
module only decides whether ``launch_blocker`` returns a queue reason.
"""

from __future__ import annotations

import time
from types import MappingProxyType

from .admission import AdmissionController
from .program_conflicts import classify_program_conflicts
from .program_reducer import project_program

DEFAULT_LIMITS = MappingProxyType({"max_active_children": 4, "max_launches_per_window": 2,
                                   "window_seconds": 60})
ACTIVE_STATES = frozenset({"RUNNING", "VERIFYING", "REVIEWING", "WAITING"})
FACTS = {"FAILED": ("run", "FAILED"), "RECOVERY_REQUIRED": ("run", "FAILED"),
         "RECOMPOSE_BLOCKED": ("run", "FAILED"), "CANCELLED": ("run", "CANCELLED"),
         "DRAFT_READY": ("verification", None), "MERGED": ("settlement", None),
         "ALREADY_SATISFIED": ("settlement", None)}


def _history_facts(mission_id, history, fact) -> list:
    """Rank candidate changes before work at the same delivery, preserving fresh work."""
    ranked, previous, latest = [], None, ("", mission_id)
    for row in sorted(history, key=lambda row: (row["created_at"], row["id"])):
        latest = (row["created_at"], row["id"])
        head = row.get("candidate_head")
        if not head:
            continue
        if previous is not None and head != previous:
            ranked.append((latest, 0, {"kind": "change", "change_kind": "candidate", "child": mission_id}))
        previous = head
    if fact is not None:
        ranked.append((latest, 1, fact))
    return ranked


def reducer_input(contract: dict, state_of, *, history_of=None) -> dict:
    """Read canonical states and optional Run/head history into creation-ranked facts.

    ``history_of(child)`` returns rows with created_at, id and optional
    candidate_head. Without history, the existing child states are preserved.
    """
    children, facts = [], []
    for child in sorted(contract["children"], key=lambda row: row["mission_id"]):
        mission_id = child["mission_id"]
        children.append({"identity": mission_id, "depends_on": list(child["dependencies"]), "preconditions": []})
        state = state_of(mission_id)
        kind, run_state = ("run", "RUNNING") if state in ACTIVE_STATES else FACTS.get(state, (None, None))
        fact = None if kind is None else {"kind": kind, "child": mission_id, "mission_state": state}
        if kind == "run":
            fact.update(run_id=mission_id, state=run_state)
        facts.extend(_history_facts(mission_id, history_of(mission_id) if history_of else [], fact))
    facts = [{**fact, "sequence": sequence} for sequence, (_rank, _phase, fact)
             in enumerate(sorted(facts, key=lambda row: (row[0], row[1], row[2]["child"])))]
    return {"identity": contract["program_id"], "children": children, "facts": facts,
            "required_postconditions": [], "final_proof": list(contract["final_proof_requirements"]) or ["none"]}


def _dependency_reason(child: dict) -> str:
    waiting = sorted(str(reason.get("dependency") or reason.get("kind"))
                     for reason in child["blocked_reasons"] + child["pending_reasons"])
    return f"child is {child['state']}; waiting on {', '.join(waiting) or 'nothing named'}"


def _occupancy(order, states, launched_at, now: float, window) -> tuple[list[str], list[str]]:
    """The active siblings, and the siblings that entered RUNNING inside the window."""
    active = [mission_id for mission_id in order if states[mission_id] in ACTIVE_STATES]
    recent = [mission_id for mission_id in order
              if (at := launched_at(mission_id)) is not None and now - at < window]
    return active, recent


def _dependency_waits(order, projected, active) -> dict[str, str]:
    return {mission_id: _dependency_reason(projected[mission_id]) for mission_id in order
            if not projected[mission_id]["ready"] and mission_id not in active}


def _launchable(child: dict, state) -> bool:
    return child["ready"] and state not in ACTIVE_STATES and state not in FACTS


def _held_reason(limits, cap_bound: bool, holders) -> str:
    if cap_bound:
        held = f"active cap {limits['max_active_children']}"
    else:
        held = f"launch window of {limits['max_launches_per_window']} per {limits['window_seconds']}s"
    return f"child waits in integration_order: {held} held by {', '.join(holders)}"


def ready_set(contract: dict, projection: dict, *, state_of, launched_at, now: float,
              limits=None, dossier_of=None) -> tuple[list[str], dict[str, str]]:
    """The children admitted now, in integration order, and the reason each other child waits.

    ``state_of`` reads a child's canonical mission state; ``launched_at`` the
    time it entered RUNNING, kept through every later state, or None before
    launch or when the time is unknown; ``dossier_of`` its impact dossier.
    A ready child that conflicts with an active or already admitted sibling
    waits without taking a cap or window slot. Active and ended children are
    neither admitted nor waiting.
    """
    limits = {**DEFAULT_LIMITS, **(limits or {})}
    order = list(contract["integration_order"])
    projected = {row["identity"]: row for row in projection["children"]}
    states = {mission_id: state_of(mission_id) for mission_id in order}
    active, recent = _occupancy(order, states, launched_at, now, limits["window_seconds"])
    waiting = _dependency_waits(order, projected, active)
    admitted = []
    for mission_id in order:
        if not _launchable(projected[mission_id], states[mission_id]):
            continue
        conflicts = conflict_reasons(contract, mission_id, active + admitted, dossier_of or (lambda child: None))
        cap_room = limits["max_active_children"] - len(active) - len(admitted)
        window_room = limits["max_launches_per_window"] - len(recent) - len(admitted)
        if conflicts:
            waiting[mission_id] = "; ".join(conflicts)
        elif min(cap_room, window_room) > 0:
            admitted.append(mission_id)
        else:
            cap_bound = cap_room <= window_room
            waiting[mission_id] = _held_reason(limits, cap_bound, (active if cap_bound else recent) + admitted)
    return admitted, waiting


def _protected(paths, prefixes) -> list[str]:
    return sorted({prefix for path in paths for prefix in prefixes
                   if path.rstrip("/") == prefix.rstrip("/") or path.startswith(prefix.rstrip("/") + "/")
                   or prefix.startswith(path.rstrip("/") + "/")})


def _match_text(match: dict) -> str:
    if match["kind"] == "writable_paths":
        return (f"writable path {match['left']['child_identity']}:{match['left']['fact']} overlaps "
                f"{match['right']['child_identity']}:{match['right']['fact']}")
    return f"proven {match['kind']} fact {match['identity']}"


def _findings(evidence: dict, paths, prefixes) -> list[str]:
    """Path overlaps, protected prefixes, empty scopes and proven shared facts; never a dossier gap."""
    findings = [_match_text(match) for match in evidence["matches"]]
    findings += [f"{child} touches protected prefix {prefix}"
                 for child in evidence["protected_scope_children"] for prefix in _protected(paths[child], prefixes)]
    findings += [f"{gap['child_identity']} has empty writable_paths" for gap in evidence["gaps"]
                 if gap["kind"] == "empty_writable_scope"]
    return findings


def conflict_reasons(contract: dict, candidate: str, active, dossier_of) -> list[str]:
    """Why ``candidate`` must wait for the ``active`` siblings it conflicts with; empty to launch."""
    paths = {child["mission_id"]: list(child["authority"]["writable_paths"]) for child in contract["children"]}
    prefixes = AdmissionController.PROTECTED_ADMISSION_PREFIXES
    rows = [{"identity": mission_id, "approved_writable_paths": paths[mission_id],
             "repository_binding": contract["repository"], "impact_dossier": dossier_of(mission_id)}
            for mission_id in [candidate, *sorted(active)]]
    reasons = []
    for result in classify_program_conflicts(rows, protected_prefixes=prefixes)["results"]:
        if candidate not in result["children"]:
            continue
        other = next(child for child in result["children"] if child != candidate)
        findings = _findings(result["evidence"], paths, prefixes)
        if findings:
            reasons.append(f"{candidate} conflicts with active {other}: {'; '.join(findings)}")
    return reasons


def child_blocker(graph, revision, mission_id, *, reload, state_of, launched_at, dossier_of,
                  now=None, limits=None, history_of=None) -> str | None:
    """None to launch; otherwise one 'queued: program ...' reason for this child of ``revision``.

    ``reload(graph, revision)`` returns the verified revision; its
    ProgramContractError or the reducer's ProgramRefused propagates so the
    caller can hold every child of a revision that no longer verifies.
    """
    contract = reload(graph, revision).contract.to_dict()
    projection = project_program(reducer_input(contract, state_of, history_of=history_of))
    prefix = f"queued: program {projection['program_identity']}"
    _admitted, waiting = ready_set(contract, projection, state_of=state_of, launched_at=launched_at,
                                   now=time.time() if now is None else now, limits=limits, dossier_of=dossier_of)
    return f"{prefix} {waiting[mission_id]}" if mission_id in waiting else None
