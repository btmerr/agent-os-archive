"""Deterministic, read-only reconciliation of one approved Build and its records.

Source ids identify graph nodes; delivery-attempt references identify the existing
journal by mission, attempt and recorded time. Missing observations stay unknown.
The version commits to canonical JSON of the seven sections preceding version.
"""

import json
from collections.abc import Mapping

from .bundles import collect_mission_bundle, is_binding_review, verification_evidence
from .completion_view import gaps
from .ids import canonical_json, content_digest
from .mission_contract import mission_contract
from .outcome import outcome_receipt
from .overseer import path_allowed

__all__ = ["reconcile_build"]
_UNKNOWN = "not_recorded"


def _known(value):
    return _UNKNOWN if value is None or value == "" else value


def _plain(value):
    if isinstance(value, Mapping):
        return {key: _plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    return _known(value)


def _fields(node, names):
    return {"source_node_id": node.id,
            **{name: _known(node.payload.get(name)) for name in names}}


def _nodes(bundle, name):
    return [node for run in bundle.runs for node in getattr(run, name)]


def _reviews(bundle):
    return [node for node in _nodes(bundle, "reviews") if is_binding_review(node.payload)]


def _evidence(bundle):
    return verification_evidence(_nodes(bundle, "evidence"))


def _changes(bundle):
    nodes = _evidence(bundle) + _nodes(bundle, "events")
    return [node for node in nodes if isinstance(node.payload.get("manifest"), dict)]


def _paths(payload):
    manifest = payload.get("manifest") or {}
    entries = manifest.get("entries")
    if not isinstance(entries, list):
        return None
    return sorted({entry[key] for entry in entries for key in ("old_path", "new_path")
                   if entry.get(key)})


def _scope_deviations(node, contract):
    paths = _paths(node.payload)
    rows = []
    # An absent grant is unknown, whereas a recorded empty grant permits no paths.
    if paths is not None and "writable_paths" in contract.values:
        rows = [{"kind": "outside_writable_paths", "path": path,
                 "source_node_id": node.id}
                for path in paths if not path_allowed(path, list(contract.writable_paths))]
    return rows + _limit_deviations(node, contract)


def _limit_deviations(node, contract):
    stats = node.payload.get("candidate_stats") or {}
    rows = []
    for name, observed in (("max_files", stats.get("files")),
                           ("max_diff_lines", stats.get("diff_lines"))):
        limit = getattr(contract.limits, name)
        if type(observed) is int and limit is not None and observed > limit:
            rows.append({"kind": "limit_overage", "limit": name, "approved": limit,
                         "observed": observed, "source_node_id": node.id})
    return rows


def _verification(node):
    from .build_explanation import _verification_step
    return {**_fields(node, ("head_commit", "observations", "candidate_stats")),
            "step": _verification_step(node), "changed_paths": _known(_paths(node.payload))}


def _review(node):
    from .build_explanation import _review_step
    return {**_fields(node, ("head_commit", "blockers", "reviewed_criteria")),
            "step": _review_step(node)[0]}


def _attempts(history, mission_id):
    return [{"source": {"kind": "delivery_attempt", "mission_id": mission_id,
                        "attempt_id": _known(row.get("attempt_id")),
                        "recorded_at": _known(row.get("recorded_at"))},
             **{key: _known(row.get(key)) for key in
                ("phase", "run_id", "pr_id", "receipt_id", "abandoned")}}
            for row in history]


def _run_observations(bundle):
    from .build_explanation import _run_step
    return {
        "runs": [{"source_node_id": row.run.id, "step": _run_step(row)[0]}
                 for row in bundle.runs],
        "verification": [_verification(node) for node in _evidence(bundle)],
        "reviews": [_review(node) for node in _reviews(bundle)],
        "changes": [{**_fields(node, ("head_commit", "candidate_stats")),
                     "changed_paths": _known(_paths(node.payload))} for node in _changes(bundle)],
    }


def _observed(bundle, history):
    return {
        **_run_observations(bundle),
        "pull_requests": [_fields(node, ("url", "head_commit", "state"))
                          for node in _nodes(bundle, "pull_requests")],
        "receipts": [_fields(node, ("effect", "run", "sha", "disposition", "failed_modules"))
                     for node in bundle.receipts],
        "merge_attempts": _attempts(history, bundle.mission.id),
        "transitions": [_fields(node, ("state", "trigger", "detail"))
                        for node in bundle.events
                        if node.payload.get("kind") == "workflow.transition"],
    }


def _criteria(bundle, receipt):
    rows = []
    certificate = receipt["completion_certificate"]
    for row in certificate["criteria"]:
        refs = row["evidence_refs"]
        rows.append({**row, "source_node_id": refs[0] if refs else bundle.mission.id,
                     "observation": row["classification"] if refs else _UNKNOWN})
    return rows


def _deviations(bundle, receipt, contract, criteria):
    rows = [item for node in _changes(bundle)
            for item in _scope_deviations(node, contract)]
    by_name = {row["criterion"]: row for row in criteria}
    rows += [{"kind": "criterion_not_supported", **gap,
              "source_node_id": by_name[gap["criterion"]]["source_node_id"],
              "evidence_refs": by_name[gap["criterion"]]["evidence_refs"]}
             for gap in gaps(receipt)]
    blocking = receipt["completion_certificate"].get("blocking_review_refs", [])
    rows += [{"kind": "review_blocker", "source_node_id": review.id,
              "blockers": _known(review.payload.get("blockers"))}
             for review in _reviews(bundle) if review.id in blocking]
    return rows


def _pr_effects(graph, pr):
    return {node.payload.get("effect") for _, node in graph.neighbors(
        pr.id, edge_type="receipt_of", direction="in") if node.type == "Receipt"}


def _open_prs(graph, bundle):
    rows, merged_prs = [], set()
    for pr in _nodes(bundle, "pull_requests"):
        effects = _pr_effects(graph, pr)
        if "merge" in effects:
            merged_prs.add(pr.id)
        elif "pull_request_closed" not in effects and pr.payload.get("state") != "CLOSED":
            rows.append({"kind": "open_pull_request", "source_node_id": pr.id,
                         "state": _known(pr.payload.get("state")),
                         "message": "Pull request opened; closure or merge is not recorded."})
    return rows, merged_prs


def _unresolved(graph, bundle, receipt, attempts):
    rows, merged_prs = _open_prs(graph, bundle)
    latest = {row["source"]["attempt_id"]: row for row in attempts}
    rows += [{"kind": "merge_attempt_not_merged", **row} for row in latest.values()
             if row["phase"] != "merged" and row["pr_id"] not in merged_prs]
    if receipt["claims"]["deployed"]["status"] == _UNKNOWN:
        rows.append({"kind": "deployment_evidence_not_recorded",
                     "source_node_id": bundle.mission.id, "status": _UNKNOWN})
    rows += [{"kind": "open_decision", **_fields(node, ("title", "question"))}
             for node, answers in bundle.decisions if not answers]
    return rows


def _candidate(bundle, receipt):
    head = receipt["completion_certificate"]["candidate_binding"].get("candidate_head")
    nodes = ([run.run for run in bundle.runs] + _evidence(bundle)
             + _reviews(bundle) + _nodes(bundle, "pull_requests"))
    matching = [node.id for node in nodes if head and head in
                (node.payload.get("candidate_head"), node.payload.get("head_commit"))]
    return {"value": _known(head), "source_node_ids": matching}


def _links(bundle, attempts, criteria):
    nodes = ([bundle.mission, *bundle.events, *bundle.receipts]
             + [run.run for run in bundle.runs] + _nodes(bundle, "events")
             + _evidence(bundle) + _reviews(bundle) + _nodes(bundle, "pull_requests"))
    for decision, answers in bundle.decisions:
        nodes += [decision, *answers]
    refs = {node.id: {"kind": "graph_node", "node_id": node.id, "node_type": node.type}
            for node in nodes}
    for row in criteria:
        for ref in row["evidence_refs"]:
            refs.setdefault(ref, {"kind": "graph_node", "node_id": ref})
    return [refs[key] for key in sorted(refs)] + [row["source"] for row in attempts]


def _stopped(observed, receipt):
    transitions = observed["transitions"]
    if transitions:
        row = transitions[-1]
        if row["detail"] != _UNKNOWN:
            return f"Recorded state {row['state']}: {row['detail']}"
    blocking = receipt["completion_certificate"].get("blocking_review_refs")
    if blocking:
        return "Binding review blocked the result."
    checks = observed["verification"]
    if checks and checks[-1]["step"]["passed"].get("value") is False:
        return checks[-1]["step"]["diagnosis"]["summary"]
    state = receipt["completion_certificate"].get("mission_state")
    return f"Recorded Build state: {state}; stop reason: not_recorded." if state else _UNKNOWN


def _changed_text(observed):
    changes = [row["changed_paths"] for row in observed["changes"]]
    recorded = [paths for paths in changes if isinstance(paths, list)]
    paths = sorted({path for paths in recorded for path in paths})
    if not recorded:
        return _UNKNOWN
    return "Recorded changed paths: " + (", ".join(paths) or "none.")


def _return_to_work(observed, receipt, unresolved, links):
    classifications = [f"{row['criterion']}: {row['classification']}"
                       for row in receipt["completion_certificate"]["criteria"]]
    decisions = [row for row in unresolved if row["kind"] == "open_decision"]
    next_decision = "; ".join(str(row["question"] if row["question"] != _UNKNOWN
                                  else row["title"]) for row in decisions)
    return {"changed": _changed_text(observed),
            "verified": "; ".join(classifications) if classifications else _UNKNOWN,
            "stopped": _stopped(observed, receipt),
            "next_decision": next_decision or _UNKNOWN, "links": links}


def reconcile_build(graph, mission_id: str) -> dict:
    """Return approval, observations and remaining effects without graph writes."""
    from .build_explanation import _merge_attempts
    bundle = collect_mission_bundle(graph, mission_id)
    contract = mission_contract(dict(bundle.mission.payload))
    receipt = outcome_receipt(graph, bundle)
    observed = _observed(bundle, _merge_attempts(graph, mission_id))
    observed["candidate_head"] = _candidate(bundle, receipt)
    criteria = _criteria(bundle, receipt)
    links = _links(bundle, observed["merge_attempts"], criteria)
    unresolved = _unresolved(graph, bundle, receipt, observed["merge_attempts"])
    approved = {"source_node_id": bundle.mission.id,
                **{key: _known(contract.values.get(key)) for key in
                   ("goal", "outcome", "writable_paths", "success_criteria", "limits",
                    "included_scope", "excluded_scope", "verification_commands", "network")},
                "base_commit": _known(contract.repository.base_commit)}
    result = {"approved": approved, "observed": observed, "criteria": criteria,
              "deviations": _deviations(bundle, receipt, contract, criteria),
              "unresolved_effects": unresolved,
              "return_to_work": _return_to_work(observed, receipt, unresolved, links),
              "links": links}
    # Canonical serialization also detaches nested record values from the graph.
    result = json.loads(canonical_json(_plain(result)))
    return {**result, "version": content_digest(result)}
