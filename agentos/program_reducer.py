"""Deterministic projection of one approved Program's child states.

This module is a *projection*, not a lifecycle state machine.  It reads
durable Mission, Run, Receipt, Evidence, Decision, and Answer facts and
returns what those facts already say.  It performs no admission, grants no
capacity, cancels no Run, and writes nothing.  Every state it reports is
derived; nothing is remembered between calls.

The rules it enforces
---------------------
- A child projects ``ready`` only when every asserted precondition holds.
  A precondition whose fact is absent is *unknown*, never "satisfied", and
  it is reported as a visible failure.
- A base, goal, shared-obligation, dependency, or candidate change
  invalidates exactly the affected descendant closure: the changed child
  and every child that transitively depends on it.  Nothing is mutated and
  nothing is deleted; the caller receives new derived state facts to
  append.
- An invalidated child whose Run is still RUNNING keeps projecting
  ``running`` and raises a Decision.  The reducer never ends a live Run.
- A Program projects complete only when every required postcondition holds
  and the declared final proof has passed.  All children ending is *not*
  sufficient and is reported as such.
- Polling never advances state.  Poll, heartbeat, and model-narration
  facts are inert: they are dropped before ordering, so a projection with
  them is byte-identical to a projection without them.  A narrated claim
  is never a transition.
- A cyclic dependency declaration refuses the Program instead of
  projecting a state.
- Output is byte-identical across graph iteration order and across epoch
  numbering.  Facts are ordered by ``(epoch, sequence)`` and the output
  carries the resulting dense *rank*, never the raw epoch or sequence, so
  any order-preserving epoch renumbering yields the same bytes.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from copy import deepcopy
from typing import Any

from .ids import canonical_json

SCHEMA_VERSION = 1

#: Every state a child may project.  There is no "unknown" state: an
#: unknown fact blocks the child and is named in ``visible_failures``.
CHILD_STATES = (
    "pending", "ready", "running", "blocked", "invalidated",
    "integrated", "verified", "settled",
)

#: States that satisfy a downstream dependency and count as "ended".
ENDED_CHILD_STATES = frozenset({"integrated", "verified", "settled"})

#: Facts that carry no state transition.  Dropped before ordering so they
#: cannot shift a rank, a state, or a byte of the projection.
INERT_FACT_KINDS = frozenset({
    "poll", "heartbeat", "note", "narration", "model_narration",
})

#: Change classes that invalidate a descendant closure.
CHANGE_KINDS = frozenset({
    "base", "goal", "shared_obligation", "dependency", "candidate",
})

#: Change classes that always target the whole Program.
PROGRAM_SCOPED_CHANGE_KINDS = frozenset({"base", "goal", "shared_obligation"})

RUN_STATES = frozenset({"PENDING", "RUNNING", "ENDED", "FAILED", "CANCELLED"})

WORK_FACT_KINDS = frozenset({"run", "integration", "verification", "settlement"})

#: Required field names per recognised fact kind.
_REQUIRED_FIELDS = {
    "condition": ("condition", "holds"),
    "run": ("child", "run_id", "state"),
    "integration": ("child",),
    "verification": ("child",),
    "settlement": ("child",),
    "change": ("change_kind",),
    "final_proof": ("proof", "verdict"),
}

#: Reason kinds that mean a fact is absent or no longer trustworthy.  These
#: are surfaced as visible failures; a merely unmet condition is not a
#: failure, it is known, legitimate, unfinished work.
_FAILURE_KINDS = frozenset({
    "missing_precondition_fact", "stale_precondition_fact", "run_failed",
    "missing_postcondition_fact", "stale_postcondition_fact",
    "missing_final_proof", "failed_final_proof", "stale_final_proof",
})

AUTHORITY = {
    "advisory_only": True,
    "append_only": True,
    "authorizes_launch": False,
    "authorizes_integration": False,
    "cancels_runs": False,
    "capacity_change": {"repository": 0, "engine": 0, "host": 0},
}


class ProgramRefused(ValueError):
    """The Program cannot be projected at all; no state is reported."""

    def __init__(self, code: str, **detail: Any) -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"program_reducer.{code}")


def _refuse(code: str, **detail: Any) -> None:
    raise ProgramRefused(code, **detail)


def _is_sequence(value: Any) -> bool:
    return isinstance(value, Sequence) and not isinstance(value, (str, bytes))


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


# -- declared shape ----------------------------------------------------------

def _child_spec(child: Any, index: int) -> dict[str, Any]:
    if not isinstance(child, Mapping):
        _refuse("child_invalid", index=index)
    identity = child.get("identity")
    if identity is None or identity == "":
        _refuse("child_identity_missing", index=index)
    preconditions = child.get("preconditions", [])
    if not _is_sequence(preconditions) or any(
            not isinstance(name, str) or not name for name in preconditions):
        _refuse("child_preconditions_invalid", child=deepcopy(identity))
    dependencies = child.get("depends_on", [])
    if not _is_sequence(dependencies):
        _refuse("child_depends_on_invalid", child=deepcopy(identity))
    return {
        "identity": deepcopy(identity),
        "key": canonical_json(identity),
        "preconditions": sorted(set(preconditions)),
        "dependencies": sorted({canonical_json(item): deepcopy(item)
                                for item in dependencies}.items()),
    }


def _child_specs(program: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    children = program.get("children")
    if not _is_sequence(children):
        _refuse("children_invalid")
    specs: dict[str, dict[str, Any]] = {}
    for index, child in enumerate(children):
        spec = _child_spec(child, index)
        if spec["key"] in specs:
            _refuse("duplicate_child_identity", child=spec["identity"])
        specs[spec["key"]] = spec
    for spec in specs.values():
        for key, identity in spec["dependencies"]:
            if key not in specs:
                _refuse("unknown_dependency",
                        child=spec["identity"], dependency=identity)
    return dict(sorted(specs.items()))


def _topological_order(specs: Mapping[str, dict[str, Any]]) -> list[str]:
    """Dependency-first order, or refuse the Program on a cycle.

    The refusal names every child the cycle leaves unordered, which is the
    cycle itself plus anything waiting behind it.
    """
    remaining = {key: {dep for dep, _ in spec["dependencies"]}
                 for key, spec in specs.items()}
    order: list[str] = []
    while remaining:
        free = sorted(key for key, deps in remaining.items() if not deps)
        if not free:
            _refuse("dependency_cycle",
                    children=[specs[key]["identity"] for key in sorted(remaining)])
        for key in free:
            del remaining[key]
            order.append(key)
        for deps in remaining.values():
            deps.difference_update(free)
    return order


# -- durable facts -----------------------------------------------------------

def _validate_fact_shape(fact: Mapping[str, Any], kind: str,
                         child_keys: frozenset[str]) -> None:
    """Every fact must be attributable and orderable."""
    for field in _REQUIRED_FIELDS[kind]:
        value = fact.get(field)
        if value is None or value == "":
            _refuse("fact_field_missing", kind=kind, field=field)
    if not _is_int(fact.get("sequence")):
        _refuse("fact_sequence_invalid", kind=kind, sequence=fact.get("sequence"))
    if not _is_int(fact.get("epoch", 0)):
        _refuse("fact_epoch_invalid", kind=kind, epoch=fact.get("epoch"))
    child = fact.get("child")
    if child is not None and canonical_json(child) not in child_keys:
        _refuse("unknown_child", kind=kind, child=deepcopy(child))


def _validate_fact_values(fact: Mapping[str, Any], kind: str) -> None:
    """A vocabulary the reducer does not know is refused, never coerced."""
    if kind == "run" and fact["state"] not in RUN_STATES:
        _refuse("run_state_invalid", state=fact["state"])
    if kind == "change" and fact["change_kind"] not in CHANGE_KINDS:
        _refuse("change_kind_invalid", change_kind=fact["change_kind"])
    if kind == "condition" and not isinstance(fact["holds"], bool):
        _refuse("condition_holds_invalid", condition=fact["condition"])


def _order_key(fact: Mapping[str, Any]) -> tuple[int, int, str]:
    """Total order over facts that ignores the epoch's numeric value.

    The epoch and sequence rank the fact; the canonical body (with the
    epoch removed) breaks a tie without letting epoch renumbering reorder
    two facts that share an ordinal.
    """
    body = {name: value for name, value in fact.items() if name != "epoch"}
    return (fact.get("epoch", 0), fact["sequence"], canonical_json(body))


def _prepare_facts(program: Mapping[str, Any],
                   child_keys: frozenset[str]) -> list[dict[str, Any]]:
    facts = program.get("facts")
    if not _is_sequence(facts):
        _refuse("facts_invalid")
    accepted: list[Mapping[str, Any]] = []
    for fact in facts:
        if not isinstance(fact, Mapping):
            _refuse("fact_invalid", fact=deepcopy(fact))
        kind = fact.get("kind")
        if kind in INERT_FACT_KINDS:
            continue
        if kind not in _REQUIRED_FIELDS:
            _refuse("unknown_fact_kind", kind=deepcopy(kind))
        _validate_fact_shape(fact, kind, child_keys)
        _validate_fact_values(fact, kind)
        accepted.append(fact)
    accepted.sort(key=_order_key)
    return [{"order": order, "kind": fact["kind"],
             "child_key": (None if fact.get("child") is None
                           else canonical_json(fact["child"])),
             "fact": deepcopy(fact)}
            for order, fact in enumerate(accepted)]


def _condition_index(facts: Sequence[Mapping[str, Any]]) -> dict[tuple, dict]:
    """Latest condition fact per (child scope, condition name).

    A later fact supersedes an earlier one for projection purposes; the
    earlier fact is neither mutated nor removed from the caller's input.
    """
    index: dict[tuple, dict] = {}
    for record in facts:
        if record["kind"] != "condition":
            continue
        scope = (record["child_key"], record["fact"]["condition"])
        index[scope] = record
    return index


# -- invalidation ------------------------------------------------------------

def _dependents(specs: Mapping[str, dict[str, Any]]) -> dict[str, set[str]]:
    edges: dict[str, set[str]] = {key: set() for key in specs}
    for key, spec in specs.items():
        for dependency, _ in spec["dependencies"]:
            edges[dependency].add(key)
    return edges


def _closure(start: str, dependents: Mapping[str, set[str]]) -> set[str]:
    seen = {start}
    frontier = [start]
    while frontier:
        for dependent in sorted(dependents[frontier.pop()]):
            if dependent not in seen:
                seen.add(dependent)
                frontier.append(dependent)
    return seen


def _change_record(record: Mapping[str, Any], specs: Mapping[str, dict[str, Any]],
                   dependents: Mapping[str, set[str]],
                   latest_work: Mapping[str, int | None]) -> dict[str, Any]:
    """One change and the exact descendant closure it reaches."""
    change_kind = record["fact"]["change_kind"]
    scoped_to_program = (record["child_key"] is None
                         or change_kind in PROGRAM_SCOPED_CHANGE_KINDS)
    targets = sorted(set(specs) if scoped_to_program
                     else _closure(record["child_key"], dependents))
    invalidated = [key for key in targets if latest_work[key] is not None
                   and latest_work[key] < record["order"]]
    return {
        "at": record["order"],
        "change_kind": change_kind,
        "scope": "program" if scoped_to_program else "child",
        "child": deepcopy(record["fact"].get("child")),
        "reason": deepcopy(record["fact"].get("reason")),
        "closure": [specs[key]["identity"] for key in targets],
        "invalidated": [specs[key]["identity"] for key in invalidated],
        "target_keys": targets,
    }


def _change_records(facts: Sequence[Mapping[str, Any]],
                    specs: Mapping[str, dict[str, Any]],
                    latest_work: Mapping[str, int | None]) -> list[dict[str, Any]]:
    dependents = _dependents(specs)
    return [_change_record(record, specs, dependents, latest_work)
            for record in facts if record["kind"] == "change"]


# -- child projection --------------------------------------------------------

def _precondition_status(name: str, spec: Mapping[str, Any],
                         conditions: Mapping[tuple, dict],
                         change_at: int | None) -> dict[str, Any]:
    record = conditions.get((spec["key"], name)) or conditions.get((None, name))
    if record is None:
        return {"condition": name, "status": "missing", "at": None}
    source = record["fact"].get("source")
    dependency_keys = {key for key, _ in spec["dependencies"]}
    attribution = ("dependency"
                   if source is not None
                   and canonical_json(source) in dependency_keys else "external")
    if change_at is not None and record["order"] < change_at:
        status = "stale"
    elif record["fact"]["holds"]:
        status = "holds"
    else:
        status = "unmet"
    return {"condition": name, "status": status, "at": record["order"],
            "attribution": attribution, "source": deepcopy(source)}


def _precondition_reasons(statuses: Sequence[Mapping[str, Any]]) -> tuple[list, list]:
    blocked, pending = [], []
    for status in statuses:
        if status["status"] == "missing":
            blocked.append({"kind": "missing_precondition_fact",
                            "condition": status["condition"]})
        elif status["status"] == "stale":
            blocked.append({"kind": "stale_precondition_fact",
                            "condition": status["condition"], "at": status["at"]})
        elif status["status"] == "unmet":
            reason = {"kind": "unmet_precondition", "condition": status["condition"],
                      "at": status["at"]}
            if status["attribution"] == "dependency":
                pending.append({**reason, "source": deepcopy(status["source"])})
            else:
                blocked.append(reason)
    return blocked, pending


def _dependency_reasons(spec: Mapping[str, Any],
                        states: Mapping[str, str]) -> tuple[list, list]:
    blocked, pending = [], []
    for key, identity in spec["dependencies"]:
        state = states[key]
        if state in ENDED_CHILD_STATES:
            continue
        reason = {"dependency": deepcopy(identity), "dependency_state": state}
        if state == "blocked":
            blocked.append({"kind": "dependency_blocked", **reason})
        else:
            pending.append({"kind": "dependency_incomplete", **reason})
    return blocked, pending


def _run_view(bucket: Sequence[Mapping[str, Any]]) -> dict[str, Any] | None:
    runs = [record for record in bucket if record["kind"] == "run"]
    if not runs:
        return None
    latest = runs[-1]
    return {"run_id": deepcopy(latest["fact"]["run_id"]),
            "state": latest["fact"]["state"],
            "resumed": bool(latest["fact"].get("resumed")),
            "at": latest["order"]}


def _evidence_state(bucket: Sequence[Mapping[str, Any]]) -> str | None:
    kinds = {record["kind"] for record in bucket}
    for kind, state in (("settlement", "settled"), ("verification", "verified"),
                        ("integration", "integrated")):
        if kind in kinds:
            return state
    return None


def _child_state(*, invalidated: bool, running: bool, evidence: str | None,
                 blocked: Sequence, pending: Sequence) -> str:
    if invalidated:
        # A live Run is never ended by this projection.
        return "running" if running else "invalidated"
    if running:
        return "running"
    if evidence is not None:
        return evidence
    if blocked:
        return "blocked"
    return "pending" if pending else "ready"


def _child_reasons(spec: Mapping[str, Any], conditions: Mapping[tuple, dict],
                   change_at: int | None, states: Mapping[str, str],
                   run: Mapping[str, Any] | None) -> tuple[list, list, list]:
    """Precondition statuses, and why the child is blocked or pending."""
    statuses = [_precondition_status(name, spec, conditions, change_at)
                for name in spec["preconditions"]]
    blocked, pending = _precondition_reasons(statuses)
    dependency_blocked, dependency_pending = _dependency_reasons(spec, states)
    blocked.extend(dependency_blocked)
    pending.extend(dependency_pending)
    if run is not None and run["state"] == "FAILED":
        blocked.append({"kind": "run_failed", "run_id": run["run_id"],
                        "at": run["at"]})
    return statuses, blocked, pending


def _project_child(spec: Mapping[str, Any], bucket: Sequence[Mapping[str, Any]],
                   conditions: Mapping[tuple, dict], change_at: int | None,
                   latest_work: int | None,
                   states: Mapping[str, str]) -> dict[str, Any]:
    run = _run_view(bucket)
    statuses, blocked, pending = _child_reasons(
        spec, conditions, change_at, states, run)
    invalidated = (change_at is not None and latest_work is not None
                   and latest_work < change_at)
    running = run is not None and run["state"] == "RUNNING"
    state = _child_state(invalidated=invalidated, running=running,
                         evidence=_evidence_state(bucket),
                         blocked=blocked, pending=pending)
    return {
        "identity": deepcopy(spec["identity"]),
        "state": state,
        "ready": state == "ready",
        "running": running,
        "invalidated": invalidated,
        "invalidated_at": change_at if invalidated else None,
        "run": run,
        "depends_on": [deepcopy(identity) for _, identity in spec["dependencies"]],
        "preconditions": statuses,
        "blocked_reasons": sorted(blocked, key=canonical_json),
        "pending_reasons": sorted(pending, key=canonical_json),
        "derived_from": [record["order"] for record in bucket],
        "at": bucket[-1]["order"] if bucket else None,
    }


# -- completion --------------------------------------------------------------

def _postcondition_gap(name: str, conditions: Mapping[tuple, dict],
                       latest_change: int | None) -> dict[str, Any] | None:
    """Why one required postcondition does not count as satisfied.

    A required postcondition belongs to the Program, so only a
    Program-scoped condition fact (one naming no child) can satisfy it.
    """
    record = conditions.get((None, name))
    if record is None:
        return {"kind": "missing_postcondition_fact", "postcondition": name}
    if latest_change is not None and record["order"] < latest_change:
        return {"kind": "stale_postcondition_fact", "postcondition": name,
                "at": record["order"]}
    if not record["fact"]["holds"]:
        return {"kind": "unmet_postcondition", "postcondition": name,
                "at": record["order"]}
    return None


def _final_proof_gap(proof: Any, facts: Sequence[Mapping[str, Any]],
                     latest_change: int | None) -> tuple[dict | None, dict | None]:
    matches = [record for record in facts
               if record["kind"] == "final_proof"
               and record["fact"]["proof"] == proof]
    if not matches:
        return {"kind": "missing_final_proof", "proof": deepcopy(proof)}, None
    record = matches[-1]
    view = {"proof": deepcopy(proof), "verdict": record["fact"]["verdict"],
            "at": record["order"]}
    if record["fact"]["verdict"] != "pass":
        return {"kind": "failed_final_proof", **view}, view
    if latest_change is not None and record["order"] < latest_change:
        return {"kind": "stale_final_proof", **view}, view
    return None, view


def _completion_contract(program: Mapping[str, Any]) -> tuple[list[str], Any]:
    """The declared bar for completion, refused rather than assumed."""
    required = program.get("required_postconditions", [])
    if not _is_sequence(required) or any(
            not isinstance(name, str) or not name for name in required):
        _refuse("required_postconditions_invalid")
    proof = program.get("final_proof")
    if proof is None or proof == "":
        _refuse("final_proof_undeclared")
    return sorted(set(required)), proof


def _completion(program: Mapping[str, Any], conditions: Mapping[tuple, dict],
                facts: Sequence[Mapping[str, Any]], children: Sequence[Mapping],
                latest_change: int | None) -> dict[str, Any]:
    names, proof = _completion_contract(program)
    gaps = [gap for gap in (_postcondition_gap(name, conditions, latest_change)
                            for name in names) if gap is not None]
    proof_gap, proof_view = _final_proof_gap(proof, facts, latest_change)
    if proof_gap is not None:
        gaps.append(proof_gap)
    return {
        "complete": not gaps,
        "required_postconditions": names,
        "satisfied_postconditions": [
            name for name in names
            if name not in {gap.get("postcondition") for gap in gaps}],
        "final_proof": proof_view,
        "gaps": sorted(gaps, key=canonical_json),
        "children_all_ended": all(child["state"] in ENDED_CHILD_STATES
                                  for child in children),
        "children_all_ended_is_sufficient": False,
    }


# -- public entry point ------------------------------------------------------

def project_program(program: Mapping[str, Any]) -> dict[str, Any]:
    """Project one approved Program from its durable facts alone.

    ``program`` declares an ``identity``, its ``children`` (each with an
    ``identity``, its asserted ``preconditions`` by condition name, and its
    ``depends_on`` child identities), the ``required_postconditions`` and
    ``final_proof`` that define completion, and the durable ``facts``.

    Raises :class:`ProgramRefused` when the Program cannot be projected at
    all — a cyclic dependency, an unrecognised fact kind, an unorderable
    fact, or a fact naming a child that was never declared.  Facts that are
    merely *absent* do not refuse the Program: they block the child they
    gate and are named in ``visible_failures``.
    """
    if not isinstance(program, Mapping):
        _refuse("program_invalid")
    identity = program.get("identity")
    if identity is None or identity == "":
        _refuse("program_identity_missing")
    specs = _child_specs(program)
    order = _topological_order(specs)
    facts = _prepare_facts(program, frozenset(specs))
    conditions = _condition_index(facts)
    buckets, latest_work = _child_facts(specs, facts)

    changes = _change_records(facts, specs, latest_work)
    change_at = _change_at(specs, changes)
    latest_change = max((change["at"] for change in changes), default=None)

    projected: dict[str, dict[str, Any]] = {}
    states: dict[str, str] = {}
    for key in order:
        projected[key] = _project_child(
            specs[key], buckets[key], conditions, change_at[key],
            latest_work[key], states)
        states[key] = projected[key]["state"]

    children = [projected[key] for key in sorted(projected)]
    completion = _completion(program, conditions, facts, children, latest_change)
    return {
        "schema_version": SCHEMA_VERSION,
        "program_identity": deepcopy(identity),
        "children": children,
        "invalidation": _invalidation(changes, children),
        "completion": completion,
        "decisions": _decisions(identity, children),
        "derived_facts": _derived_facts(identity, children, completion),
        "visible_failures": _visible_failures(identity, children, completion),
        "authority": deepcopy(AUTHORITY),
    }


def _child_facts(specs: Mapping[str, dict[str, Any]],
                 facts: Sequence[Mapping[str, Any]]) -> tuple[dict, dict]:
    """Each child's own facts, and the rank of its latest work fact."""
    buckets: dict[str, list] = {key: [] for key in specs}
    for record in facts:
        if record["child_key"] is not None:
            buckets[record["child_key"]].append(record)
    latest_work = {
        key: max((record["order"] for record in bucket
                  if record["kind"] in WORK_FACT_KINDS), default=None)
        for key, bucket in buckets.items()}
    return buckets, latest_work


def _change_at(specs: Mapping[str, dict[str, Any]],
               changes: Sequence[Mapping[str, Any]]) -> dict[str, int | None]:
    """The latest change reaching each child, by rank."""
    return {key: max((change["at"] for change in changes
                      if key in change["target_keys"]), default=None)
            for key in specs}


def _invalidation(changes: Sequence[Mapping[str, Any]],
                  children: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    closure = {canonical_json(child): child
               for change in changes for child in change["closure"]}
    return {
        "closure": sorted(closure.values(), key=canonical_json),
        "invalidated": [deepcopy(child["identity"]) for child in children
                        if child["invalidated"]],
        "changes": [{name: value for name, value in change.items()
                     if name != "target_keys"} for change in changes],
    }


def _decisions(identity: Any, children: Sequence[Mapping[str, Any]]) -> list[dict]:
    """One Decision per invalidated child whose Run is still RUNNING."""
    return [{
        "kind": "program.invalidated_child_running",
        "program": deepcopy(identity),
        "child": deepcopy(child["identity"]),
        "run_id": deepcopy(child["run"]["run_id"]),
        "invalidated_at": child["invalidated_at"],
        "question": ("The child's declared base, goal, shared obligation, "
                     "dependency, or candidate changed while its Run is still "
                     "RUNNING. Decide whether to let the Run finish or to stop "
                     "it; this projection does neither."),
        "authority": deepcopy(AUTHORITY),
    } for child in children if child["invalidated"] and child["running"]]


def _derived_facts(identity: Any, children: Sequence[Mapping[str, Any]],
                   completion: Mapping[str, Any]) -> list[dict]:
    """New facts to append.  No input fact is mutated or removed."""
    facts = [{
        "kind": "program.child_state",
        "program": deepcopy(identity),
        "child": deepcopy(child["identity"]),
        "state": child["state"],
        "invalidated": child["invalidated"],
        "invalidated_at": child["invalidated_at"],
        "derived_from": list(child["derived_from"]),
    } for child in children]
    facts.append({
        "kind": "program.completion",
        "program": deepcopy(identity),
        "complete": completion["complete"],
        "gaps": deepcopy(completion["gaps"]),
    })
    return facts


def _visible_failures(identity: Any, children: Sequence[Mapping[str, Any]],
                      completion: Mapping[str, Any]) -> list[dict]:
    """Absent or untrustworthy facts, stated rather than assumed away."""
    failures = [{"child": deepcopy(child["identity"]), **reason}
                for child in children for reason in child["blocked_reasons"]
                if reason["kind"] in _FAILURE_KINDS]
    failures.extend({"program": deepcopy(identity), **gap}
                    for gap in completion["gaps"] if gap["kind"] in _FAILURE_KINDS)
    return sorted(failures, key=canonical_json)
