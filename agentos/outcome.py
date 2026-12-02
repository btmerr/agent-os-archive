"""Truthful, shared outcome receipt derived from existing mission artifacts."""

from __future__ import annotations

import re

from collections.abc import Mapping, Sequence

from .mission_contract import mission_contract
from .bundles import (
    MissionBundle, is_binding_review, project_mission_settlement,
)

_CONFIRMED = "confirmed"
_FAILED = "failed"
_MISSING = "not_recorded"
_NA = "not_applicable"

CERTIFICATE_CLASSIFICATIONS = frozenset({
    "verified", "review-supported", "owner-observed", "unobserved",
    "violated", "invalidated",
})
_SATISFIED_CLASSIFICATIONS = frozenset({
    "verified", "review-supported", "owner-observed",
})
_OWNER_PROOF_TYPES = frozenset({"browser", "device", "owner"})
_PROOF_TYPE_ALIASES = {
    "verification": "command", "harness": "command", "test": "command",
    "independent_review": "review", "independent-review": "review",
    "physical_device": "device", "physical-device": "device",
    "browser_observation": "browser", "owner_observation": "owner",
    "diff_hygiene": "diff", "manifest_hygiene": "manifest",
}


def _claim(status: str, refs=()) -> dict:
    return {"status": status, "evidence_refs": list(dict.fromkeys(refs))}


def _proof_type(value: object) -> str:
    normalized = str(value or "").strip().casefold().replace(" ", "_")
    return _PROOF_TYPE_ALIASES.get(normalized, normalized or "review")


def _mapping(value: object) -> dict:
    return dict(value) if isinstance(value, Mapping) else {}


def _value(payload: Mapping, *names: str):
    binding = payload.get("binding")
    candidate = payload.get("candidate_binding")
    for source in (payload, binding, candidate):
        if not isinstance(source, Mapping):
            continue
        for name in names:
            if source.get(name) not in (None, ""):
                return source[name]
    return None


def _certificate_binding(payload: Mapping) -> dict:
    """Normalize only recorded binding fields; never manufacture identity."""
    return {
        "candidate_head": _value(payload, "candidate_head", "head_commit"),
        "manifest_digest": _value(payload, "manifest_digest"),
        "environment": _value(
            payload, "environment_digest", "environment", "environment_id"),
        "freshness": _value(
            payload, "freshness_digest", "freshness_binding", "freshness"),
    }


def _same_binding(observed: Mapping, required: Mapping) -> bool:
    return all(
        required.get(key) in (None, "")
        or observed.get(key) == required.get(key)
        for key in ("candidate_head", "manifest_digest", "environment", "freshness")
    )


def _candidate_certificate_binding(run, evidence, reviews, override=None) -> dict:
    explicit = _mapping(override)
    if explicit:
        return _certificate_binding(explicit)
    for node in reversed([*evidence, *reviews]):
        binding = _certificate_binding(node.payload)
        if binding["manifest_digest"] or binding["candidate_head"]:
            return binding
    return _certificate_binding(run.run.payload if run else {})


def _obligation_rows(payload: Mapping) -> list[Mapping]:
    """Read dependency-authored obligations without defining a second schema.

    Current graphs use criterion obligations, while the aliases keep the read
    projection total over pre-release fixtures produced by the dependency
    missions.  The certificate does not write or migrate any of them.
    """
    for key in (
        "criterion_obligations", "success_criterion_obligations",
        "outcome_obligations", "proof_obligations",
    ):
        value = payload.get(key)
        if isinstance(value, list):
            return [row for row in value if isinstance(row, Mapping)]
        if isinstance(value, Mapping):
            return [
                {"criterion": criterion, **_mapping(row)}
                for criterion, row in value.items()
            ]
    return []


def _criterion_obligations(payload: Mapping, criteria: Sequence[str]) -> list[dict]:
    from .proof_stages import placement
    coverage = payload.get("criteria_coverage")
    command_criteria = {
        criterion
        for row in coverage if isinstance(row, list)
        for criterion in row if isinstance(criterion, str)
    } if isinstance(coverage, list) else set()
    authored: dict[str, Mapping] = {}
    for row in _obligation_rows(payload):
        criterion = row.get("criterion") or row.get("success_criterion")
        if isinstance(criterion, str) and criterion in criteria:
            authored.setdefault(criterion, row)
    result = []
    for criterion in criteria:
        row = authored.get(criterion, {})
        proof = row.get("required_proof_type", row.get(
            "proof_type", row.get("required_proof")))
        if isinstance(proof, Mapping):
            proof = proof.get("type") or proof.get("kind")
        if proof is None:
            proof = "command" if criterion in command_criteria else "review"
        deferred = row.get("deferred_to") or row.get("deferred_gate")
        if row.get("deploy_gate") is True:
            deferred = "unconditional_deploy_gate"
        binding = _certificate_binding(_mapping(row.get("binding")))
        fields = row.get("binding_fields") or row.get("bindings")
        if not isinstance(fields, list):
            fields = ["candidate_head", "manifest_digest"]
            fields.extend(key for key in ("environment", "freshness")
                          if binding.get(key) not in (None, ""))
        result.append({
            "criterion": criterion,
            "required_proof_type": _proof_type(proof),
            "probe": row.get("probe"),
            "required": row.get("required", not bool(row.get("advisory"))) is True,
            "deferred_to": str(deferred) if deferred else None,
            "binding": binding,
            "binding_fields": tuple(
                key for key in (
                    "candidate_head", "manifest_digest", "environment", "freshness")
                if key in fields),
            **({"stage": row["stage"], "environment": placement(row)[1],
                "command": row.get("command")} if row.get("stage") else {}),
        })
    return result


def _observation_signal(observation: Mapping) -> str | None:
    if (observation.get("timed_out") is True
            or observation.get("exit_code") not in (None, 0)
            or observation.get("passed") is False
            or str(observation.get("status") or "").casefold()
            in {"failed", "failure", "red", "violated"}):
        return "failed"
    if (observation.get("exit_code") == 0
            or observation.get("passed") is True
            or str(observation.get("status") or "").casefold()
            in {"passed", "success", "green", "observed", "verified"}):
        return "passed"
    return None


def _explicit_criterion_observations(node, *, harness_browser=False) -> list[dict]:
    payload = node.payload
    rows = payload.get("criterion_observations")
    if not isinstance(rows, list):
        rows = payload.get("outcome_observations")
    result = []
    if isinstance(rows, list):
        for row in rows:
            if not isinstance(row, Mapping):
                continue
            criterion = row.get("criterion") or row.get("success_criterion")
            proof = row.get("proof_type") or row.get("required_proof_type")
            if isinstance(criterion, str) and proof:
                result.append({
                    "criterion": criterion, "proof_type": _proof_type(proof),
                    "signal": _observation_signal(row),
                    "binding": _certificate_binding({**payload, **row}),
                    "owner": _owner_recorded(
                        node, {**payload, **row}), "ref": node.id,
                    "harness_browser": harness_browser and row.get("proof_type") == "browser",
                })
    owner_criteria = payload.get("owner_observed_criteria")
    if isinstance(owner_criteria, list):
        for criterion in owner_criteria:
            if isinstance(criterion, str):
                result.append({
                    "criterion": criterion,
                    "proof_type": _proof_type(payload.get("proof_type") or "owner"),
                    "signal": _observation_signal(payload) or "passed",
                    "binding": _certificate_binding(payload),
                    "owner": _owner_recorded(node, payload), "ref": node.id,
                })
    return result


def _owner_recorded(node, payload: Mapping) -> bool:
    creator = str(node.provenance.get("creator") or "").strip().casefold()
    observer = str(
        payload.get("observer") or payload.get("observed_by") or ""
    ).strip().casefold()
    explicit = payload.get("owner_observed") is True
    return explicit and (creator in {"owner", "human_owner", "brian"}
                         or observer in {"owner", "human_owner", "brian"})


def _criterion_signals(bundle: MissionBundle, run, obligations: Sequence[Mapping]) -> list[dict]:
    if run is None:
        return []
    payload = bundle.mission.payload
    coverage = payload.get("criteria_coverage")
    signals: list[dict] = []
    for node in run.evidence:
        observations = node.payload.get("observations")
        if isinstance(coverage, list) and isinstance(observations, list):
            for mapped, observation in zip(coverage, observations):
                if not isinstance(mapped, list) or not isinstance(observation, Mapping):
                    continue
                signal = _observation_signal(observation)
                for criterion in mapped:
                    if isinstance(criterion, str) and signal:
                        signals.append({
                            "criterion": criterion, "proof_type": "command",
                            "signal": signal,
                            "binding": _certificate_binding(node.payload),
                            "owner": False, "ref": node.id,
                        })
        verified = node.payload.get("verified_criteria")
        if isinstance(verified, list):
            for criterion in verified:
                if isinstance(criterion, str):
                    signals.append({
                        "criterion": criterion, "proof_type": "command",
                        "signal": "passed",
                        "binding": _certificate_binding(node.payload),
                        "owner": False, "ref": node.id,
                    })
        signals.extend(_explicit_criterion_observations(node))
    execution_engine = _engine_identity(
        run.run.payload.get("engine") or run.run.payload.get("execution_engine"))
    for node in run.reviews:
        if not is_binding_review(node.payload):
            continue
        reviewed = node.payload.get("reviewed_criteria")
        reviewer = _engine_identity(node.payload.get("reviewer_engine"))
        approved = (_decisive_signal(node.payload) == _CONFIRMED
                    or node.payload.get("approve") is True)
        if (not isinstance(reviewed, list) or not approved or not execution_engine
                or not reviewer or reviewer == execution_engine):
            continue
        for criterion in reviewed:
            if isinstance(criterion, str):
                signals.append({
                    "criterion": criterion, "proof_type": "review",
                    "signal": "passed",
                    "binding": _certificate_binding(node.payload),
                    "owner": False, "ref": node.id,
                })
        signals.extend(_explicit_criterion_observations(node))
    for node in bundle.events:
        from .ids import content_digest
        from .mission import mission_digest
        trusted_browser = (node.provenance.get('creator') == 'agentos'
            and node.payload.get('kind') == 'criterion.browser_observed'
            and node.payload.get('mission_id') == bundle.mission.id
            and node.payload.get('run_id') == run.run.id
            and node.payload.get('mission_digest') == mission_digest(dict(payload))
            and node.payload.get('probe_digest') == content_digest([
                row for row in obligations if row['required_proof_type'] == 'browser'])
            and _mapping(node.payload.get('containment')).get('applied') is True)
        signals.extend(_explicit_criterion_observations(node, harness_browser=trusted_browser))
    return signals


def completion_certificate(
    graph, bundle: MissionBundle, *, mission_state: str | None = None,
    mission_snapshot: tuple[str | None, str | None] | None = None,
    settlement_projection=None, candidate_binding: Mapping | None = None,
) -> dict:
    """Classify every approved success criterion from candidate-bound facts.

    This is a deterministic read projection.  Missing facts remain missing;
    review prose is never parsed as observation; and stale facts are retained
    only to explain invalidation and the smallest proof rerun set.
    """
    canonical, run_id, _ = project_mission_settlement(
        graph, bundle, mission_state=mission_state,
        mission_snapshot=mission_snapshot, projection=settlement_projection)
    run = next((row for row in bundle.runs if row.run.id == run_id), None)
    if run is None and bundle.runs:
        run = bundle.runs[-1]
    evidence = list(run.evidence) if run else []
    reviews = [node for node in (run.reviews if run else [])
               if is_binding_review(node.payload)]
    binding = _candidate_certificate_binding(
        run, evidence, reviews, override=candidate_binding)
    criteria_value = bundle.mission.payload.get("success_criteria")
    criteria = list(dict.fromkeys(
        row for row in criteria_value or [] if isinstance(row, str)
    )) if isinstance(criteria_value, list) else []
    obligations = _criterion_obligations(bundle.mission.payload, criteria)
    signals = _criterion_signals(bundle, run, obligations)
    from .host_proof import receipt_signals
    signals.extend(receipt_signals(bundle, run, obligations, binding))
    rows = []
    deferred_proof = []
    rerun_proof = []
    for obligation in obligations:
        criterion = obligation["criterion"]
        proof_type = obligation["required_proof_type"]
        if proof_type == "live":
            from .live_proof import criterion_result
            live_row = criterion_result(graph, bundle, obligation)
            rows.append(live_row)
            if obligation["required"] and live_row["classification"] != "verified":
                rerun_proof.append({"criterion": criterion, "proof_type": "live"})
            continue
        required_binding = {
            key: ((obligation["binding"].get(key) or binding.get(key))
                  if key in obligation["binding_fields"] else None)
            for key in binding
        }
        relevant = [row for row in signals
                    if row["criterion"] == criterion
                    and row["proof_type"] == proof_type]
        if obligation.get('stage') == 'pre_landing':
            relevant = [row for row in relevant if row.get('stage') == 'pre_landing'
                        and row.get('environment') == 'host']
        if proof_type in _OWNER_PROOF_TYPES:
            relevant = [row for row in relevant if row["owner"] or (
                proof_type == "browser" and row.get("harness_browser"))]
        current = [row for row in relevant
                   if _same_binding(row["binding"], required_binding)]
        stale = [row for row in relevant
                 if row["signal"] == "passed"
                 and not _same_binding(row["binding"], required_binding)]
        latest = current[-1] if current else None
        if latest and latest["signal"] == "failed":
            classification = "violated"
            refs = [latest["ref"]]
        elif latest and latest["signal"] == "passed":
            classification = (
                "owner-observed" if proof_type in _OWNER_PROOF_TYPES and latest["owner"]
                else "review-supported" if proof_type == "review"
                else "verified")
            refs = list(dict.fromkeys(
                row["ref"] for row in current if row["signal"] == "passed"))
        elif stale:
            classification = "invalidated"
            refs = list(dict.fromkeys(row["ref"] for row in stale))
        else:
            classification = "unobserved"
            refs = []
        deferred = obligation["deferred_to"]
        if obligation.get('stage') in {'pre_landing', 'post_deploy', 'owner_acceptance'}:
            deferred = obligation['stage']
        if (deferred is None and classification == "unobserved"
                and any(isinstance(node.payload.get("skipped"), Mapping)
                        and node.payload["skipped"].get("verification") is True
                        for node in evidence)
                and proof_type == "command"):
            deferred = "unconditional_deploy_gate"
        row = {
            "criterion": criterion,
            "classification": classification,
            "required_proof_type": proof_type,
            "required": obligation["required"],
            "evidence_refs": refs,
            "candidate_binding": required_binding,
            **({'stage': obligation['stage'], 'environment': obligation['environment']}
               if obligation.get('stage') else {}),
        }
        rows.append(row)
        if deferred and classification not in _SATISFIED_CLASSIFICATIONS:
            deferred_proof.append({
                "criterion": criterion, "proof_type": proof_type,
                "gate": deferred,
            })
        elif obligation["required"] and classification in {
                "unobserved", "invalidated", "violated"}:
            rerun_proof.append({
                "criterion": criterion, "proof_type": proof_type,
            })
    required_rows = [row for row in rows if row["required"]]
    deferred_criteria = {row["criterion"] for row in deferred_proof}
    latest_review = reviews[-1] if reviews else None
    blocking_review_refs = ([latest_review.id] if latest_review
        and (latest_review.payload.get("approve") is False
             or latest_review.payload.get("verdict") in {"reject", "rejected", "block", "blocked"}) else [])
    ready = not blocking_review_refs and all(
        row["classification"] in _SATISFIED_CLASSIFICATIONS
        or row["criterion"] in deferred_criteria
        or row["required_proof_type"] == "live"
        for row in required_rows
    )
    complete = bool(criteria) and not blocking_review_refs and all(
        row["classification"] in _SATISFIED_CLASSIFICATIONS
        for row in required_rows
    ) and not deferred_proof
    return {
        "version": 1,
        "mission_id": bundle.mission.id,
        "run_id": run.run.id if run else None,
        "candidate_binding": binding,
        "candidate_ready": ready,
        "complete": complete,
        "green": complete,
        "criteria": rows,
        "deferred_proof": deferred_proof,
        "rerun_proof": rerun_proof,
        **({"blocking_review_refs": blocking_review_refs} if blocking_review_refs else {}),
        "applicable": isinstance(criteria_value, list) and bool(criteria),
        "mission_state": canonical,
    }


def _engine_identity(value: object) -> str | None:
    identity = str(value or "").strip().casefold()
    return identity or None


def _decisive_signal(payload) -> str | None:
    """One node's legacy pass/fail fields, reduced to a single verdict.

    Failure signals always win over pass signals from any field: a node
    that carries both (e.g. ``exit_code == 0`` but ``status == "failed"``)
    is untrustworthy, not a pass, so it fails closed rather than depending
    on which field happened to be checked first.
    """
    failed = (
        payload.get("exit_code") not in (None, 0)
        or payload.get("passed") is False
        or payload.get("status") in {"failed", "failure", "red"}
    )
    if failed:
        return _FAILED
    ok = (
        payload.get("exit_code") == 0
        or payload.get("passed") is True
        or payload.get("status") in {"passed", "success", "green"}
    )
    return _CONFIRMED if ok else None


def _candidate_binding(nodes) -> tuple[str | None, str | None]:
    """The (manifest_digest, head_commit) the claim must bind to: the
    newest node that names a manifest_digest, same rule the evidence pack's
    changed-file manifest already uses (see evidence.py). Runs with no bound
    evidence retain their legacy projection; once a binding exists, unbound
    legacy evidence is not evidence about that candidate.
    """
    for node in reversed(nodes):
        digest = node.payload.get("manifest_digest")
        if digest:
            return digest, node.payload.get("head_commit")
    return None, None


def _bound_to_candidate(node, binding: tuple[str | None, str | None]) -> bool:
    manifest_digest, head_commit = binding
    if manifest_digest is None:
        return head_commit is None or node.payload.get("head_commit") == head_commit
    if head_commit is None:
        return False
    if node.payload.get("manifest_digest") != manifest_digest:
        return False
    if node.payload.get("head_commit") != head_commit:
        return False
    return True


def _verification_claim(nodes, *, binding=None) -> dict:
    """One forward pass over evidence bound to the candidate's exact
    manifest and head: the latest decisive node wins outright, and
    non-decisive (skipped, informational, stale-manifest, wrong-head)
    evidence can neither confirm nor displace it.
    """
    binding = binding if binding is not None else _candidate_binding(nodes)
    status, deciding = _MISSING, None
    for node in nodes:
        if not _bound_to_candidate(node, binding):
            continue
        signal = _decisive_signal(node.payload)
        if signal is None:
            continue
        status, deciding = signal, node
    return _claim(status, [deciding.id] if deciding is not None else [])


def _already_satisfied_evidence(verification):
    return [
        node for node in verification
        if isinstance(node.payload.get("already_satisfied_claim"), dict)
    ]


def _already_satisfied_events(events):
    return [
        node for node in events
        if node.payload.get("kind") == "workflow.transition"
        and node.payload.get("state") == "ALREADY_SATISFIED"
    ]


def _acceptance_events(events):
    return [
        node for node in events
        if node.payload.get("kind") in {
            "owner.accepted", "outcome.accepted", "mission.accepted"}
    ]


def _base_deployments(graph, mission) -> list:
    """Deploy receipts attesting the approved base commit is live, if any."""
    base = mission_contract(mission.payload).repository.base_commit
    if re.fullmatch(r"[0-9a-f]{40}", base) is None:
        return []
    from .storage.node_reads import select
    found = {}
    for field in ("deployed_commit", "merge_commit"):
        for node in select(graph, "Receipt", payload={"effect": "deploy", field: base}, limit=20):
            found[node.id] = node
    return [found[key] for key in sorted(found)]


def _already_satisfied_receipt(bundle: MissionBundle, verification, deployments=()) -> dict:
    """Project a verified no-change settlement without inventing delivery.

    No candidate, pull request, merge or review exists, so those claims are
    not applicable. The outcome is deployed exactly when the approved base it
    was verified against is attested live; that deploy receipt is cited.
    """
    bound = _already_satisfied_evidence(verification)
    transitions = _already_satisfied_events(bundle.events)
    refs = [*(node.id for node in bound), *(node.id for node in transitions)]
    acceptance = _acceptance_events(bundle.events)
    verified = _verification_claim(bound)
    claims = {
        name: _claim(_NA, refs)
        for name in ("candidate", "pull_request", "merged", "independently_reviewed")
    }
    claims["deployed"] = (_claim(_CONFIRMED, [node.id for node in deployments])
                          if deployments else _claim(_NA, refs))
    claims["verified"] = verified
    claims["owner_accepted"] = _claim(
        _CONFIRMED if acceptance else _MISSING,
        [node.id for node in acceptance],
    )
    return {
        "version": 1,
        "overall": "already_satisfied",
        "requested_outcome": str(bundle.mission.payload.get("goal") or ""),
        "claims": claims,
        "unresolved_work": [],
        "residual_risk": (
            ["verified"] if verified["status"] == _MISSING else []
        ),
        "recovery": None,
    }


def outcome_receipt(
    graph, bundle: MissionBundle, *, mission_state: str | None = None,
    mission_snapshot: tuple[str | None, str | None] | None = None,
    settlement_projection=None,
) -> dict:
    """Project claims conservatively; absence of evidence never becomes truth."""
    canonical, run_id, settlement = project_mission_settlement(
        graph, bundle, mission_state=mission_state,
        mission_snapshot=mission_snapshot, projection=settlement_projection)
    run = next((row for row in bundle.runs if row.run.id == run_id), None)
    if run is None and bundle.runs:
        run = bundle.runs[-1]

    prs = list(run.pull_requests) if run else []
    current_pr_ids = {node.id for node in prs}
    evidence = list(run.evidence) if run else []
    reviews = [node for node in (run.reviews if run else [])
               if is_binding_review(node.payload)]
    latest_review = reviews[-1] if reviews else None
    verdict = (
        str(latest_review.payload.get("verdict") or "").lower()
        if latest_review else ""
    )
    review_passed = bool(
        latest_review and (
            latest_review.payload.get("approve") is True
            or verdict in {"approve", "approved", "pass", "passed"}))
    execution_engine = _engine_identity(
        run.run.payload.get("engine")
        or run.run.payload.get("execution_engine")
        if run else None
    )
    reviewer_engine = _engine_identity(
        latest_review.payload.get("reviewer_engine")
        if latest_review else None
    )
    review_independent = bool(
        execution_engine
        and reviewer_engine
        and execution_engine != reviewer_engine
    )
    verification = [
        node for node in evidence
        if not (
            isinstance(node.payload.get("skipped"), dict)
            and node.payload["skipped"].get("verification") is True
        )
        and (
            node.payload.get("kind") in {"verification", "verification_result"}
            or "passed" in node.payload
            or "observations" in node.payload
            or "exit_code" in node.payload
        )
    ]
    if canonical == "ALREADY_SATISFIED":
        receipt = _already_satisfied_receipt(
            bundle, verification, _base_deployments(graph, bundle.mission))
        receipt["completion_certificate"] = completion_certificate(
            graph, bundle, mission_snapshot=(canonical, run_id),
            settlement_projection=settlement_projection)
        return receipt
    verification_skipped = any(
        isinstance(node.payload.get("skipped"), dict)
        and node.payload["skipped"].get("verification") is True
        for node in evidence
    )
    review_skipped = any(
        isinstance(node.payload.get("skipped"), dict)
        and node.payload["skipped"].get("review") is True
        for node in evidence
    )
    candidate = _candidate_certificate_binding(run, evidence, reviews)
    verified = _verification_claim(verification, binding=(
        candidate["manifest_digest"], candidate["candidate_head"]))
    merge_receipts = [
        node for node in bundle.receipts
        if node.payload.get("effect") == "merge"
        and (run_id is None or node.payload.get("run") == run_id)
    ]
    deploy_receipts = [
        node for node in bundle.receipts
        if node.payload.get("effect") in {
            "deploy", "deployed", "deployment", "health_proof"}
        and (run_id is None or node.payload.get("run") == run_id)
    ]
    closure_receipts = [
        node for node in bundle.receipts
        if node.payload.get("effect") == "pull_request_closed"
        and run_id is not None
        and node.payload.get("run") == run_id
        and node.payload.get("pull_request_state") == "CLOSED"
        and node.payload.get("merged") is False
        and any(
            linked.type == "PullRequest" and linked.id in current_pr_ids
            for _, linked in graph.neighbors(
                node.id, edge_type="receipt_of", direction="out")
        )
    ]
    closure_recorded = canonical == "CANCELLED" and bool(closure_receipts)
    acceptance = [
        node for node in bundle.events
        if node.payload.get("kind") in {
            "owner.accepted", "outcome.accepted", "mission.accepted"}
    ]

    if settlement.merged:
        overall = "merged"
    elif settlement.superseded_by:
        overall = "superseded"
    elif closure_recorded:
        overall = "stopped"
    elif canonical == "DRAFT_READY":
        overall = "draft_ready"
    elif canonical in {"FAILED", "CANCELLED"}:
        overall = "failed"
    elif canonical == "RECOVERY_REQUIRED":
        overall = "blocked"
    else:
        overall = "in_progress"

    candidate_refs = [run.run.id] if run else []
    candidate_refs.extend(node.id for node in evidence)
    claims = {
        "candidate": _claim(_CONFIRMED if run else _MISSING, candidate_refs),
        "pull_request": _claim(
            _CONFIRMED if prs else (_NA if canonical == "CANCELLED" else _MISSING),
            [node.id for node in prs]),
        "merged": _claim(
            _CONFIRMED if settlement.merged else
            _NA if overall == "stopped" else
            (_FAILED if merge_receipts and not settlement.merged else _MISSING),
            [node.id for node in (
                closure_receipts if overall == "stopped" else merge_receipts)]),
        "deployed": _claim(
            _CONFIRMED if deploy_receipts else
            _NA if overall == "stopped" else _MISSING,
            [node.id for node in (
                deploy_receipts if deploy_receipts else
                closure_receipts if overall == "stopped" else ())]),
        "verified": verified,
        "independently_reviewed": _claim(
            _CONFIRMED if review_independent and review_passed else
            _FAILED if review_independent and reviews else _MISSING,
            [node.id for node in reviews]),
        "owner_accepted": _claim(
            _CONFIRMED if acceptance else _MISSING,
            [node.id for node in acceptance]),
    }
    unresolved = []
    if canonical == "RECOVERY_REQUIRED":
        unresolved.append("Mission requires recovery.")
    if overall == "failed":
        unresolved.append("Requested outcome was not completed.")
    residual_claims = ["verified", "independently_reviewed"]
    if overall != "draft_ready":
        residual_claims.append("deployed")
    residual = [
        label.replace("_", " ")
        for label in residual_claims
        if claims[label]["status"] == _MISSING
        and not (
            overall == "draft_ready"
            and (
                (label == "verified" and verification_skipped)
                or (label == "independently_reviewed" and review_skipped)
            )
        )
    ]
    recovery = None
    if overall in {"blocked", "failed"}:
        recovery = {
            "status": canonical,
            "next_action": "Use the recorded mission recovery action.",
        }
    receipt = {
        "version": 1, "overall": overall,
        "requested_outcome": str(bundle.mission.payload.get("goal") or ""),
        "claims": claims, "unresolved_work": unresolved,
        "residual_risk": residual, "recovery": recovery,
    }
    receipt["completion_certificate"] = completion_certificate(
        graph, bundle, mission_snapshot=(canonical, run_id),
        settlement_projection=settlement_projection)
    from .build_delivery import endpoint
    requested_endpoint = endpoint(bundle.mission.payload)
    required = ('merged', 'deployed') if requested_endpoint == 'live' else ('merged',) if requested_endpoint == 'merged' else ('pull_request',)
    remaining = [key for key in required if claims[key]['status'] != _CONFIRMED]
    receipt['requested_delivery'] = {'endpoint': requested_endpoint, 'remaining': remaining,
        'complete': not remaining and receipt['completion_certificate'].get('complete') is True}
    if requested_endpoint != 'pull_request':
        receipt['unresolved_work'].extend('Requested delivery still requires: ' + key for key in remaining)
    current_binding = receipt["completion_certificate"]["candidate_binding"]
    current_acceptance = [node for node in acceptance
        if not node.payload.get("result_digest") or (
            node.payload.get("run_id") == run_id
            and _same_binding(_certificate_binding(node.payload), current_binding))]
    receipt["claims"]["owner_accepted"] = _claim(
        _CONFIRMED if current_acceptance else _MISSING,
        [node.id for node in current_acceptance])
    return receipt
