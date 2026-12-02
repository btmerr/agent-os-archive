"""Typed, advisory harness proposals and paired disposable evaluations.

The injected engine is trusted caller code, not a provider or sandbox. It gets
an isolated workspace per cell and must return a boolean ``passed`` and the
actual ``cost_usd`` (or None when unknown). Evaluation adopts nothing; only
``adopt`` writes a configuration, and only into a caller-named private store
that keeps the replaced configuration for a single ``rollback`` call.

A proposal whose affected components touch safety policy (agentos/policy.py
or a guarded enforcement path) is adopted only after a person on an owner
channel, other than its proposer, answers approve on an owner-only
``harness.safety_proposal`` Decision bound to the proposal digest.
"""
from __future__ import annotations

from copy import deepcopy
from decimal import Decimal
import fnmatch
import json
import math
import os
from pathlib import Path
import posixpath
import stat
import tempfile
from typing import Any, NotRequired, Protocol, TypedDict

from .ids import content_digest

SCHEMA = "agentos.harness_proposal.v1"
SAFETY_DECISION_KIND = "harness.safety_proposal"
SAFETY_OPTIONS = ("approve", "reject")
SAFETY_POLICY_PATH = "agentos/policy.py"


class HarnessProposalError(ValueError):
    """A proposal, authorization, or result cannot establish its contract."""


class HeldOutTask(TypedDict):
    id: str
    split: str


class HarnessChange(TypedDict):
    kind: str


class HarnessProposal(TypedDict):
    schema: str
    change: HarnessChange
    expected_outcome: str
    affected_components: list[str]
    held_out_set: list[HeldOutTask]
    cost_budget_usd: float
    rollback_plan: str
    digest: NotRequired[str]


class EvaluationAuthorization(TypedDict):
    kind: str
    proposal_digest: str
    scratch_root: str


class EvaluationEngine(Protocol):
    def __call__(self, *, proposal: HarnessProposal, task: HeldOutTask,
                 arm: str, workspace: Path) -> dict[str, Any]: ...


def _text(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _money(value: object) -> bool:
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


def _tasks(value: object) -> None:
    if not isinstance(value, list) or not value:
        raise HarnessProposalError("held_out_set must be a nonempty task list")
    seen = set()
    for task in value:
        if not isinstance(task, dict) or not _text(task.get("id")):
            raise HarnessProposalError("held_out_set tasks require id")
        if task["id"] in seen:
            raise HarnessProposalError("held_out_set requires unique task ids")
        if task.get("split") != "held_out":
            raise HarnessProposalError("held_out_set tasks require split held_out")
        seen.add(task["id"])


def validate(proposal: dict[str, Any]) -> HarnessProposal:
    """Return a detached proposal with its content digest; name all omissions.

    The digest covers every supplied field except ``digest`` itself. A supplied
    digest must match, so modifying a previously validated proposal is refused.
    Change details and task payloads may contain additional JSON fields.
    """
    if not isinstance(proposal, dict):
        raise HarnessProposalError("proposal must be an object")
    change = proposal.get("change")
    kind = change.get("kind") if isinstance(change, dict) else None
    missing = [name for name in ("expected_outcome", "affected_components",
                                "held_out_set", "cost_budget_usd", "rollback_plan")
               if name not in proposal or proposal[name] is None]
    if not _text(kind):
        missing.insert(0, "change.kind")
    if missing:
        raise HarnessProposalError("missing required fields: " + ", ".join(missing))
    if proposal.get("schema") != SCHEMA:
        raise HarnessProposalError(f"schema must be {SCHEMA}")
    for field in ("expected_outcome", "rollback_plan"):
        if not _text(proposal[field]):
            raise HarnessProposalError(f"{field} must be nonempty text")
    components = proposal["affected_components"]
    if not isinstance(components, list) or not components or not all(map(_text, components)):
        raise HarnessProposalError("affected_components must be a nonempty text list")
    _tasks(proposal["held_out_set"])
    budget = proposal["cost_budget_usd"]
    if not _money(budget) or budget <= 0:
        raise HarnessProposalError("cost_budget_usd must be positive and finite")
    payload = {key: value for key, value in proposal.items() if key != "digest"}
    try:
        json.dumps(payload, allow_nan=False, sort_keys=True)
        digest = content_digest(payload)
    except (TypeError, ValueError) as exc:
        raise HarnessProposalError("proposal must contain finite JSON values") from exc
    if "digest" in proposal and proposal["digest"] != digest:
        raise HarnessProposalError("proposal digest mismatch")
    return deepcopy(dict(payload, digest=digest))


def _scratch_root(authorization: EvaluationAuthorization | None, digest: str) -> Path:
    if not isinstance(authorization, dict) or authorization.get("kind") != "disposable_evaluation":
        raise HarnessProposalError("authorization requires kind disposable_evaluation")
    if authorization.get("proposal_digest") != digest:
        raise HarnessProposalError("authorization proposal_digest mismatch")
    name = authorization.get("scratch_root")
    if not _text(name):
        raise HarnessProposalError("authorization requires scratch_root")
    return _private_dir(name, "scratch_root")


def _private_dir(name: object, label: str) -> Path:
    message = f"{label} must be an owned private 0700 directory"
    if not isinstance(name, (str, os.PathLike)) or not _text(os.fspath(name)):
        raise HarnessProposalError(message)
    root = Path(name)
    try:
        metadata = root.lstat()
    except OSError as exc:
        raise HarnessProposalError(message) from exc
    if (not root.is_absolute() or not stat.S_ISDIR(metadata.st_mode)
            or metadata.st_uid != os.getuid() or stat.S_IMODE(metadata.st_mode) != 0o700):
        raise HarnessProposalError(message)
    return root


def _result(value: object) -> dict[str, Any]:
    if not isinstance(value, dict) or type(value.get("passed")) is not bool:
        raise HarnessProposalError("cell result requires boolean passed")
    cost = value.get("cost_usd")
    if cost is not None and not _money(cost):
        raise HarnessProposalError("cell cost_usd must be nonnegative and finite or unknown")
    return deepcopy(value)


def evaluate(proposal: dict[str, Any], engine: EvaluationEngine, *,
             authorization: EvaluationAuthorization | None = None) -> dict[str, Any]:
    """Run baseline then candidate for each task, checking budget before each.

    Authorization is bound to the validated digest and a user-owned 0700 root.
    Every workspace is removed even if the engine raises. Costs are reported
    after a cell: the last cell can overshoot the budget, but no next cell starts.
    Missing cost stops immediately and marks total spend unknown.
    """
    frozen = validate(proposal)
    root = _scratch_root(authorization, frozen["digest"])
    budget = Decimal(str(frozen["cost_budget_usd"]))
    spend = Decimal(0)
    cells = []
    pending = [(task, arm) for task in frozen["held_out_set"]
               for arm in ("baseline", "candidate")]
    reason = "completed"
    for task, arm in pending:
        if spend >= budget:
            reason = "cost_budget_reached"
            break
        with tempfile.TemporaryDirectory(prefix="harness-cell-", dir=root) as workspace:
            result = _result(engine(proposal=deepcopy(frozen), task=deepcopy(task),
                                    arm=arm, workspace=Path(workspace)))
        cells.append({"task_id": task["id"], "arm": arm, "result": result})
        cost = result.get("cost_usd")
        if cost is None:
            reason = "unknown_cost"
            break
        spend += Decimal(str(cost))
    remaining = [{"task_id": task["id"], "arm": arm} for task, arm in pending[len(cells):]]
    unevaluated = list(dict.fromkeys(cell["task_id"] for cell in remaining))
    return {"schema": "agentos.harness_evaluation.v1", "proposal_digest": frozen["digest"],
            "cells": cells, "cost_budget_usd": frozen["cost_budget_usd"],
            "spend_usd": "unknown" if reason == "unknown_cost" else float(spend),
            "known_spend_usd": float(spend), "stop_reason": reason,
            "unevaluated_tasks": unevaluated, "unevaluated_cells": remaining}


def compare(proposal: dict[str, Any], results: dict[str, Any]) -> dict[str, Any]:
    """Compare matched boolean outcomes and name every regression and missing arm."""
    frozen = validate(proposal)
    if not isinstance(results, dict) or results.get("proposal_digest") != frozen["digest"]:
        raise HarnessProposalError("results proposal_digest mismatch")
    cells = results.get("cells")
    if not isinstance(cells, list):
        raise HarnessProposalError("results require cells")
    pairs = {task["id"]: {} for task in frozen["held_out_set"]}
    for cell in cells:
        if not isinstance(cell, dict):
            raise HarnessProposalError("invalid result cell")
        task_id, arm = cell.get("task_id"), cell.get("arm")
        if not isinstance(task_id, str) or task_id not in pairs or arm not in ("baseline", "candidate"):
            raise HarnessProposalError("unexpected task_id or arm in results")
        if arm in pairs[task_id]:
            raise HarnessProposalError(f"duplicate result cell: {task_id}.{arm}")
        pairs[task_id][arm] = _result(cell.get("result"))
    report = {"proposal_digest": frozen["digest"], "tasks": [],
              "regressed": [], "improved": [], "unchanged": [], "unmatched": []}
    for task_id, pair in pairs.items():
        baseline, candidate = pair.get("baseline"), pair.get("candidate")
        status = "unmatched"
        if baseline is not None and candidate is not None:
            status = "unchanged"
            if baseline["passed"] != candidate["passed"]:
                status = "regressed" if baseline["passed"] else "improved"
        report[status].append(task_id)
        report["tasks"].append({"task_id": task_id, "baseline": baseline,
                                "candidate": candidate, "status": status})
    return report


def safety_components(proposal: dict[str, Any]) -> list[str]:
    """Name each affected component that is safety policy or a guarded path.

    Components are matched with fnmatch against
    review_drift.default_guarded_paths() plus agentos/policy.py, after
    normalizing ``./`` and case so a spelling variant still classifies.
    """
    from .review_drift import default_guarded_paths
    patterns = [pattern.casefold() for pattern in
                {*default_guarded_paths(), SAFETY_POLICY_PATH}]
    matched = []
    for component in validate(proposal)["affected_components"]:
        path = posixpath.normpath(component.strip()).casefold()
        if any(fnmatch.fnmatchcase(path, pattern) for pattern in patterns):
            matched.append(component)
    return matched


def request_owner_approval(graph: Any, proposal: dict[str, Any], *, proposer: str) -> Any:
    """Record the owner-only Decision a safety proposal's adoption waits on."""
    frozen = validate(proposal)
    components = safety_components(frozen)
    if not components:
        raise HarnessProposalError("proposal touches no safety policy; owner approval not required")
    if not _text(proposer):
        raise HarnessProposalError("proposer must be nonempty text")
    named = ", ".join(components)
    return graph.put_node("Decision", {
        "kind": SAFETY_DECISION_KIND, "title": "Adopt a safety-policy harness change",
        "question": f"Adopt harness proposal {frozen['digest']} touching {named}?",
        "why_now": f"{proposer} proposed: {frozen['expected_outcome']}",
        "options": list(SAFETY_OPTIONS),
        "consequence_if_ignored": "The proposal is not adopted.",
        "option_effects": {
            "approve": "Records owner approval for this exact proposal; adoption remains a separate checked operation.",
            "reject": "Records rejection; this Decision cannot authorize adoption of the proposal.",
        },
        "proposal_digest": frozen["digest"], "proposer": proposer,
        "safety_components": components, "rollback_plan": frozen["rollback_plan"],
    }, {"creator": proposer})


def _require_owner_approval(graph: Any, decision_id: object, digest: str,
                            components: list[str]) -> None:
    """Refuse unless a person on an owner channel, not the proposer, approved."""
    from . import brain_delegation, brain_trust
    prefix = f"safety proposal touching {', '.join(components)} requires owner approval"
    if graph is None or not _text(decision_id):
        raise HarnessProposalError(f"{prefix}: no approval Decision given")
    decision = graph.get(decision_id)
    if (decision is None or decision.type != "Decision"
            or decision.payload.get("kind") != SAFETY_DECISION_KIND):
        raise HarnessProposalError(f"{prefix}: {decision_id} is not a {SAFETY_DECISION_KIND} Decision")
    if decision.payload.get("proposal_digest") != digest:
        raise HarnessProposalError(f"{prefix}: approval Decision proposal_digest mismatch")
    proposers = (decision.payload.get("proposer"), decision.provenance.get("creator"))
    owner_answers = [
        answer for answer in brain_trust._answers(graph, decision)
        if answer.id > decision.id and brain_trust.owner_authorization(answer)
        and not any(brain_delegation.same_person(answer.provenance.get("creator"), name)
                    for name in proposers)]
    if not owner_answers:
        raise HarnessProposalError(
            f"{prefix}: no answer from the owner on an owner channel other than the proposer")
    refused = [answer.payload.get("choice") for answer in owner_answers
               if answer.payload.get("choice") != "approve"]
    if refused:
        raise HarnessProposalError(f"{prefix}: owner answered {refused[0]}")


def _record(path: Path) -> dict[str, Any] | None:
    """Read an adopted-configuration record; refuse one whose digest is wrong."""
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        raise HarnessProposalError(f"{path.name} is not a readable configuration record") from exc
    if (not isinstance(record, dict) or not isinstance(record.get("configuration"), dict)
            or record.get("digest") != content_digest(record["configuration"])):
        raise HarnessProposalError(f"{path.name} configuration digest mismatch")
    return record


def _write(path: Path, record: dict[str, Any]) -> None:
    descriptor, name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(record, handle, allow_nan=False, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(name, path)
    except BaseException:
        Path(name).unlink(missing_ok=True)
        raise


def adopt(proposal: dict[str, Any], comparison: dict[str, Any], *,
          store: str | os.PathLike[str], configuration: dict[str, Any],
          graph: Any = None, approval_decision_id: str | None = None) -> dict[str, Any]:
    """Make ``configuration`` current in ``store``, keeping the one it replaces.

    Requires a valid proposal, its compare() report and a user-owned 0700
    store. A proposal with safety_components() also requires ``graph`` and
    the id of its request_owner_approval() Decision, answered approve by a
    person on an owner channel other than the proposer; any owner answer
    other than approve refuses. Every check runs before any write, so a
    refusal leaves current.json and previous.json unchanged. The replaced
    record is written to previous.json before current.json is atomically
    replaced.
    """
    frozen = validate(proposal)
    if (not isinstance(comparison, dict) or not isinstance(comparison.get("tasks"), list)
            or comparison.get("proposal_digest") != frozen["digest"]):
        raise HarnessProposalError("comparison proposal_digest mismatch")
    components = safety_components(frozen)
    if components:
        _require_owner_approval(graph, approval_decision_id, frozen["digest"], components)
    root = _private_dir(store, "store")
    if not isinstance(configuration, dict):
        raise HarnessProposalError("configuration must be an object")
    try:
        json.dumps(configuration, allow_nan=False, sort_keys=True)
        digest = content_digest(configuration)
    except (TypeError, ValueError) as exc:
        raise HarnessProposalError("configuration must contain finite JSON values") from exc
    current, previous = root / "current.json", root / "previous.json"
    replaced = _record(current)
    if replaced is None:
        previous.unlink(missing_ok=True)
    else:
        _write(previous, replaced)
    _write(current, {"configuration": deepcopy(configuration), "digest": digest,
                     "proposal_digest": frozen["digest"]})
    return {"digest": digest, "previous_digest": replaced["digest"] if replaced else None}


def rollback(store: str | os.PathLike[str]) -> str:
    """Make previous.json current with one atomic rename; return its digest."""
    root = _private_dir(store, "store")
    previous = root / "previous.json"
    restored = _record(previous)
    if restored is None:
        raise HarnessProposalError("rollback refused: no previous configuration to restore")
    os.replace(previous, root / "current.json")
    return restored["digest"]
