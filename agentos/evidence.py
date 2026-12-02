"""Evidence-pack export — one self-contained, locally-integrity-checked artifact per
mission: what ran, why, who approved it, what the verdicts were, what it
cost, and the chain hashes proving none of it was rewritten.

Pure read. JSON is the canonical form; markdown is a render of it.
``usage`` here includes Oracle planning turns (via ``mission_usage``), so it
reads higher than the scoreboard's run-only cost — both are correct, they
answer different questions.
"""

from __future__ import annotations

from typing import Mapping

from . import __version__
from .bundles import (
    MissionBundle, approval_decision, collect_mission_bundle,
    is_shadow_review, project_mission_settlement, verification_evidence,
)
from .claims import evidence_claim
from .graph import Graph, Node
from .ids import content_digest, utc_now
from .mission import mission_engine_mix, render_engine_mix
from .outcome import outcome_receipt
from .projections import MissionSettlementProjection
from .seam_trace import TRACE_SCHEMA as SEAM_TRACE_SCHEMA, lane_trace_payload
from .transitions import TransitionError, check_transition
from .usage import mission_usage, parse_timestamp, run_usage_projection

FORMAT = "agentos-evidence-pack"
FORMAT_VERSION = 1


def _diagnostic_text(value: object) -> str:
    from .verification_diagnosis import tail
    text = str(value or "")
    return tail(text, lines=max(1, len(text.splitlines())))


def _failed_host_checks(row: Mapping):
    """Flatten recorded local/multi-check workers, without opening artifacts."""
    if row.get("passed") is True:
        return
    children = row.get("checks")
    local = row.get("local")
    failures = []
    if isinstance(local, Mapping):
        failures.extend(_failed_host_checks(local))
    elif isinstance(children, list) and children:
        for child in children:
            if isinstance(child, Mapping):
                failures.extend(_failed_host_checks(child))
    if failures:
        yield from failures
    elif not row.get("deferred") and (
            row.get("passed") is False or row.get("incomplete") is True
            or isinstance(row.get("exit_code"), int) and row["exit_code"] != 0):
        yield row


def host_proof_failures(bundle: MissionBundle, *, run_id: str | None = None) -> list[dict]:
    """Read-only diagnostics, attributed by bundle edges and receipt run bindings.

    Missing attribution on historical summaries inherits the containing artifact;
    explicit conflicting attribution is never reassigned to this Build. This is
    a display projection, not a proof acceptance or reuse decision.
    """
    sources = []
    for run in bundle.runs:
        if run_id is None or run.run.id == run_id:
            sources.extend((run.run.id, node, "candidate") for node in run.evidence)
    runs = {run.run.id for run in bundle.runs}
    sources.extend((node.payload.get("run"), node, "landing") for node in bundle.receipts
                   if node.payload.get("effect") == "prospective_merge_gate"
                   and node.payload.get("run") in runs
                   and (run_id is None or node.payload.get("run") == run_id))
    failures = []
    for attributed_run, node, stage in sources:
        protected = node.payload.get("protected_acceptance")
        summary = protected.get("host_proofs") if isinstance(protected, Mapping) else None
        if not isinstance(summary, Mapping):
            continue
        if (summary.get("mission_id", bundle.mission.id) != bundle.mission.id
                or summary.get("run_id", attributed_run) != attributed_run):
            continue
        head = summary.get("checked_head") or node.payload.get(
            "head_commit" if stage == "candidate" else "prospective")
        for row in summary.get("results") or []:
            if not isinstance(row, Mapping):
                continue
            for check in _failed_host_checks(row):
                tests = check.get("failing_tests")
                command = row.get("command")
                failures.append({
                    "mission_id": bundle.mission.id, "run_id": attributed_run,
                    "source_id": node.id, "stage": stage, "checked_head": head,
                    "candidate_head": summary.get("candidate_head"),
                    "criterion": _diagnostic_text(row.get("criterion")),
                    "command": [_diagnostic_text(part) for part in command]
                    if isinstance(command, list) else [],
                    "check": _diagnostic_text(check.get("check")),
                    "exit_code": check.get("exit_code"),
                    "reason": _diagnostic_text(check.get("reason") or row.get("reason")),
                    "failing_tests": [_diagnostic_text(test) for test in tests
                                      if isinstance(test, str)] if isinstance(tests, list) else [],
                    "output_tail": _diagnostic_text(check.get("output_tail")).encode("utf-8")
                    [-8192:].decode("utf-8", errors="ignore"),
                })
    return failures


def render_host_proof_failures(failures: list[dict]) -> str:
    """Same attributed recorded facts for Markdown exports and corrective replies."""
    lines = []
    for failure in failures:
        lines.extend([
            f"Required host proof failed: {' '.join(failure['command'])}",
            f"Mission: {failure['mission_id']}; Run: {failure['run_id']}; "
            f"{failure['stage']} source: {failure['source_id']}; "
            f"checked head: {failure['checked_head']}",
            f"Criterion: {failure['criterion']}; check: {failure['check']}; "
            f"exit: {failure['exit_code']}; reason: {failure['reason']}",
            "Failing tests: " + (", ".join(failure["failing_tests"]) or "none recorded"),
            "Recorded output tail:\n" + failure["output_tail"], "",
        ])
    return "\n".join(lines)


def _chain_from_integrity(aggregate: dict) -> dict:
    """Compat chain report in the payload-chain shape, driven by the
    verify_integrity() aggregate.

    ``healthy``/``first_break`` reflect the whole three-dimension aggregate
    (payload, envelope, asserted-edge chains) so an envelope-only or
    asserted-edge-only corruption is reported unhealthy. ``checked_count``/
    ``grandfathered_count`` keep reporting the payload_chain component, as
    they always have.
    """
    payload = aggregate.get("payload_chain", {})
    return {
        "healthy": aggregate["healthy"],
        "checked_count": payload.get("checked_count"),
        "grandfathered_count": payload.get("grandfathered_count"),
        "first_break": aggregate.get("first_break", aggregate.get("reason")),
    }


def evidence_pack(
    graph: Graph, mission_id: str, *, mission_state: str | None = None,
    mission_snapshot: tuple[str | None, str | None] | None = None,
    settlement_projection: MissionSettlementProjection | None = None,
) -> dict:
    """Assemble the shareable evidence pack for one mission."""
    bundle = collect_mission_bundle(graph, mission_id)
    mission = bundle.mission

    included: list[str] = [mission.id]
    if bundle.idea is not None:
        included.append(bundle.idea.id)
    if bundle.conversation is not None:
        included.append(bundle.conversation.id)
    included.extend(event.id for event in bundle.events)

    approval = None
    approval_pair = approval_decision(bundle)
    other_decisions = []
    for decision, answers in bundle.decisions:
        included.append(decision.id)
        included.extend(answer.id for answer in answers)
        if approval_pair is not None and decision.id == approval_pair[0].id:
            approval = _approval_view(decision, approval_pair[1])
            continue
        other_decisions.append({
            **_node_view(decision),
            "answers": [_node_view(answer) for answer in answers],
        })

    runs = []
    for run_bundle in bundle.runs:
        included.append(run_bundle.run.id)
        included.extend(node.id for node in run_bundle.events)
        included.extend(node.id for node in run_bundle.evidence)
        included.extend(node.id for node in run_bundle.reviews)
        included.extend(node.id for node in run_bundle.pull_requests)
        usage_event = run_bundle.usage_event
        decision_ledger = run_bundle.decision_ledger
        audit = run_bundle.choices_audit
        verification = verification_evidence(run_bundle.evidence)
        manifest_evidence = next((node for node in reversed(verification)
                                  if node.payload.get("manifest_digest")), None)
        runs.append({
            **_node_view(run_bundle.run),
            "events": [_node_view(event) for event in run_bundle.events],
            "usage": (run_usage_projection(graph, run_bundle.run, usage_event)
                      if usage_event is not None else None),
            "decision_ledger": (
                _node_view(decision_ledger)
                if decision_ledger is not None else None
            ),
            "choices_audit": (
                _node_view(audit) if audit is not None else None
            ),
            "evidence": [_node_view(node) for node in verification],
            "host_proof_failures": host_proof_failures(bundle, run_id=run_bundle.run.id),
            "reviews": [_node_view(node) for node in run_bundle.reviews],
            "pull_requests": [
                _node_view(node) for node in run_bundle.pull_requests
            ],
            "changed_file_manifest": ({
                "base_commit": manifest_evidence.payload.get("base_commit"),
                "head_commit": manifest_evidence.payload.get("head_commit"),
                "digest": manifest_evidence.payload.get("manifest_digest"),
                "summary": manifest_evidence.payload.get("manifest_summary"),
                "policy": (manifest_evidence.payload.get("manifest")
                           or {}).get("policy"),
                "manifest": manifest_evidence.payload.get("manifest"),
            } if manifest_evidence is not None else None),
        })

    included.extend(receipt.id for receipt in bundle.receipts)

    canonical_state, current_run_id, projected = project_mission_settlement(
        graph, bundle, mission_state=mission_state,
        mission_snapshot=mission_snapshot,
        projection=settlement_projection,
    )
    settlement = _settlement_view(
        graph, bundle, canonical_state, current_run_id, projected,
    )
    pack = {
        "format": FORMAT,
        "format_version": FORMAT_VERSION,
        "generated_at": utc_now(),
        "harness_version": __version__,
        "mission": {
            "id": mission.id,
            "digest": mission.digest,
            "created_at": mission.created_at,
            # Compatibility alias: state remains the canonical reducer state.
            "state": canonical_state,
            "canonical_state": canonical_state,
            "displayed_state": projected.displayed_state,
            "payload": dict(mission.payload),
            "engine_mix": mission_engine_mix(dict(mission.payload)),
        },
        "idea": _node_view(bundle.idea) if bundle.idea else None,
        "conversation": _conversation_view(bundle.conversation),
        "approval": approval,
        "other_decisions": other_decisions,
        "events": [_node_view(event) for event in bundle.events],
        "runs": runs,
        "receipts": [_node_view(receipt) for receipt in bundle.receipts],
        "settlement": settlement,
        "outcome_receipt": outcome_receipt(
            graph, bundle, mission_snapshot=(canonical_state, current_run_id),
            settlement_projection=settlement_projection),
        "usage": mission_usage(graph, mission),
        "integrity": {
            "chain": _chain_from_integrity(graph.verify_integrity()),
            "nodes": graph.chain_info(included),
            "included_node_count": len(included),
        },
    }
    chain = pack["integrity"]["chain"]
    pack["integrity"]["claim"] = evidence_claim(
        chain_healthy=bool(chain.get("healthy")))
    # generated_at is the only per-call field; excluding it makes the digest
    # a fingerprint of the mission's recorded facts, stable across exports.
    pack["pack_digest"] = content_digest(
        {key: value for key, value in pack.items() if key != "generated_at"})
    return pack


def _settlement_view(
    graph: Graph, bundle: MissionBundle, canonical_state: str | None,
    current_run_id: str | None, settlement,
) -> dict:
    """Expose the recorded proof behind the shared displayed-state verdict."""
    proof = None
    if settlement.merged:
        receipts = [
            receipt for receipt in bundle.receipts
            if receipt.payload.get("effect") == "merge"
            and receipt.payload.get("run") == current_run_id
        ]
        receipt = max(receipts, key=lambda node: node.id, default=None)
        if receipt is not None:
            proof = {"kind": "merge_receipt", "receipt": _node_view(receipt)}
    elif settlement.superseded_by:
        candidates = []
        for event in bundle.events:
            detail = event.payload.get("detail")
            if (event.payload.get("kind") == "workflow.transition"
                    and event.payload.get("state") == "CANCELLED"
                    and isinstance(detail, dict)
                    and detail.get("superseded_by")
                    == settlement.superseded_by):
                try:
                    check_transition(
                        str(event.payload.get("prior_state") or ""),
                        "CANCELLED",
                        str(event.payload.get("trigger") or ""),
                    )
                except TransitionError:
                    continue
                candidates.append(event)
        event = max(
            candidates,
            key=lambda node: (
                str(node.payload.get("at") or node.created_at), node.id,
            ),
            default=None,
        )
        if event is not None:
            detail = event.payload.get("detail") or {}
            failure_id = detail.get("failure_evidence_id")
            failure = graph.get(failure_id) if isinstance(failure_id, str) else None
            run_id = detail.get("run_id")
            run_matches = run_id == current_run_id
            linked = bool(
                failure is not None and isinstance(run_id, str)
                and any(
                    node.id == failure.id for _, node in graph.neighbors(
                        run_id, direction="out",
                    )
                )
            )
            digest_matches = bool(
                failure is not None
                and failure.digest == detail.get("failure_evidence_digest")
            )
            content_digest_matches = bool(
                failure is not None and graph.verify(failure.id)
            )
            proof = {
                "kind": "historical_closeout",
                "event": _node_view(event),
                "supersession_reference": detail.get("superseded_by"),
                "reconciliation_request_digest":
                    detail.get("reconciliation_request_digest"),
                "failure_evidence_binding": {
                    "id": failure_id,
                    "recorded_digest": detail.get("failure_evidence_digest"),
                    "node": _node_view(failure) if failure is not None else None,
                    "linked_to_run": linked,
                    "run_matches_settlement": run_matches,
                    "digest_matches": digest_matches,
                    "content_digest_matches": content_digest_matches,
                    "verified": (
                        run_matches and linked and digest_matches
                        and content_digest_matches
                    ),
                },
            }
    return {
        "canonical_state": canonical_state,
        "displayed_state": settlement.displayed_state,
        "run_id": current_run_id,
        "merged": settlement.merged,
        "superseded_by": settlement.superseded_by,
        "proof": proof,
    }


def _node_view(node: Node) -> dict:
    return {
        "id": node.id,
        "type": node.type,
        "created_at": node.created_at,
        "creator": node.provenance.get("creator"),
        "payload": dict(node.payload),
    }


def _conversation_view(conversation: Node | None) -> dict | None:
    if conversation is None:
        return None
    turns = [turn for turn in conversation.payload.get("turns") or []
             if isinstance(turn, Mapping)]
    return {
        "id": conversation.id,
        "engine": conversation.payload.get("engine"),
        "turn_count": len(turns),
        "turns": [dict(turn) for turn in turns],
    }


def _approval_view(decision: Node, answer: Node | None) -> dict:
    latency = None
    if answer is not None:
        asked = parse_timestamp(decision.created_at)
        answered = parse_timestamp(answer.created_at)
        if asked is not None and answered is not None:
            latency = round((answered - asked).total_seconds(), 1)
    return {
        "decision": _node_view(decision),
        "answer": ({
            **_node_view(answer),
            "harness_version": answer.provenance.get("harness_version"),
        } if answer is not None else None),
        "latency_seconds": latency,
    }


def render_markdown(pack: dict) -> str:
    """Render the pack as shareable markdown. Verbatim facts, no reshaping."""
    mission = pack["mission"]
    payload = mission["payload"]
    lines: list[str] = []
    out = lines.append

    out(f"# Evidence pack — {payload.get('goal', '(no goal)')}")
    out("")
    out(f"- Mission: `{mission['id']}`")
    out(f"- Digest: `{mission['digest']}`")
    state = mission.get("displayed_state") or mission.get("state")
    canonical_state = mission.get("canonical_state") or mission.get("state")
    if state:
        if canonical_state != state:
            state += f" (canonical: {canonical_state})"
        out(f"- State: {state}")
    out(f"- Generated: {pack['generated_at']} "
        f"(harness {pack['harness_version']})")
    out(f"- Pack digest: `{pack['pack_digest']}`")

    settlement = pack.get("settlement") or {}
    proof = settlement.get("proof") or {}
    if proof.get("kind") == "historical_closeout":
        binding = proof.get("failure_evidence_binding") or {}
        out("")
        out("## Settlement")
        out("")
        out(f"- Close-out Event: `{proof['event']['id']}`")
        out(f"- Superseded by: `{proof.get('supersession_reference')}`")
        out(f"- Failure evidence: `{binding.get('id')}` "
            f"(binding verified: {str(bool(binding.get('verified'))).lower()})")
        out("- Reconciliation request digest: "
            f"`{proof.get('reconciliation_request_digest')}`")

    out("")
    out("## Spec")
    out("")
    out(f"- **engines**: {render_engine_mix(mission_engine_mix(payload))}")
    for key in ("why", "outcome"):
        if payload.get(key):
            out(f"- **{key}**: {payload[key]}")
    for key in ("included_scope", "excluded_scope", "writable_paths",
                "success_criteria"):
        values = payload.get(key) or []
        if values:
            out(f"- **{key}**: " + "; ".join(str(v) for v in values))
    commands = payload.get("verification_commands") or []
    if commands:
        out("- **verification_commands**:")
        for argv in commands:
            out(f"    - `{' '.join(str(part) for part in argv)}`")

    out("")
    out("## Approval")
    out("")
    approval = pack.get("approval")
    if approval is None:
        out("- No digest-bound approval recorded.")
    else:
        answer = approval.get("answer")
        decision_payload = approval["decision"]["payload"]
        out(f"- Decision: `{approval['decision']['id']}` "
            f"(digest `{decision_payload.get('mission_digest')}`, "
            f"base `{decision_payload.get('base_commit')}`)")
        if answer is None:
            out("- Not yet answered.")
        else:
            out(f"- Approved by **{answer['payload'].get('approver')}** "
                f"at {answer['created_at']}")
            out(f"- Approved digest: `{answer['payload'].get('digest')}` "
                f"on base `{answer['payload'].get('base_commit')}`")
            if answer["payload"].get("preflight_override"):
                out("- Preflight findings were **overridden**.")
            if approval.get("latency_seconds") is not None:
                out(f"- Approval latency: {approval['latency_seconds']}s")

    out("")
    out("## Runs")
    out("")
    if not pack["runs"]:
        out("- No runs yet.")
    for index, run in enumerate(pack["runs"], start=1):
        run_payload = run["payload"]
        fix = (f", fix attempt {run_payload['fix_attempt']} "
               f"({run_payload.get('fix_cause')})"
               if run_payload.get("fix_of") else "")
        out(f"### Run {index} — {run_payload.get('engine')}{fix}")
        out("")
        out(f"- Run: `{run['id']}` ({len(run['events'])} events)")
        usage = run.get("usage")
        if usage:
            out(f"- Usage: tokens={usage.get('tokens')} "
                f"cost_usd={usage.get('cost_usd')}")
        changed_manifest = run.get("changed_file_manifest")
        if changed_manifest:
            out(f"- Changed-file manifest: `{changed_manifest.get('digest')}` "
                f"(base `{changed_manifest.get('base_commit')}`, head "
                f"`{changed_manifest.get('head_commit')}`)")
            summary = changed_manifest.get("summary") or {}
            out("    - Summary: " + ", ".join(
                f"{key}={value}" for key, value in sorted(summary.items())))
            manifest_payload = changed_manifest.get("manifest") or {}
            policy = manifest_payload.get("policy") or {}
            if policy:
                out(f"    - Policy: large-generated threshold "
                    f"{policy.get('large_generated_threshold_bytes')} bytes; "
                    f"declaration `{policy.get('review_declaration_attribute')}"
                    f"={policy.get('metadata_representation')}`")
            for entry in manifest_payload.get("entries", []):
                old_path = entry.get("old_path")
                new_path = entry.get("new_path")
                path = (f"{old_path} → {new_path}" if old_path and new_path
                        and old_path != new_path else new_path or old_path)
                flags = [name for name in ("binary", "generated", "submodule",
                                            "mode_changed", "large_generated")
                         if entry.get(name)]
                suffix = f" ({', '.join(flags)})" if flags else ""
                out(f"    - `{path}`: {entry.get('change_kind')}{suffix}")
                review = entry.get("review") or {}
                if review:
                    out(f"        - review: "
                        f"{review.get('representation') or 'none'} "
                        f"({review.get('policy')}, reason "
                        f"{review.get('reason')})")
                # Identity per side, never the artifact's bytes.
                for side in ("before", "after"):
                    descriptor = entry.get(side)
                    if not descriptor:
                        continue
                    mode = descriptor.get("mode")
                    if not descriptor.get("present"):
                        detail = "absent"
                    elif descriptor.get("content_hashed"):
                        detail = (f"sha256 `{descriptor.get('content_sha256')}`,"
                                  f" {descriptor.get('size_bytes')} bytes,"
                                  f" mode {mode}")
                    else:
                        detail = (f"{descriptor.get('object_type')} "
                                  f"`{descriptor.get('object_id')}`, "
                                  f"mode {mode} (bytes not read)")
                    out(f"        - {side}: {detail}")
        out("")
        out("#### Executor decision ledger")
        out("")
        decision_ledger = run.get("decision_ledger")
        if decision_ledger is None:
            out("- No executor decision ledger was recorded for this historical Run.")
        else:
            ledger_payload = decision_ledger["payload"]
            if ledger_payload.get("no_decisions") is True:
                out("- " + str(
                    ledger_payload.get("no_decisions_statement") or ""))
            else:
                for entry in ledger_payload.get("entries") or []:
                    out(f"- **{entry.get('confidence')}% confidence** — "
                        f"Guessed: {entry.get('guess')}")
                    out(f"    - Would have asked: "
                        f"{entry.get('would_have_asked')}")
        out("")
        out("#### Choices audit (non-binding)")
        out("")
        choices_audit = run.get("choices_audit")
        if choices_audit is None:
            out("- No choices audit was recorded for this historical Run.")
        else:
            audit_payload = choices_audit["payload"]
            if audit_payload.get("status") == "completed":
                out(f"- Auditor: {audit_payload.get('auditor_engine')}")
                if audit_payload.get("summary"):
                    out(f"- Summary: {audit_payload.get('summary')}")
                for finding in audit_payload.get("pushback") or []:
                    out(f"- **{finding.get('rank')}.** {finding.get('text')}")
            else:
                out(f"- Unavailable: {audit_payload.get('summary')}")
                for attempt in audit_payload.get("attempts") or []:
                    if attempt.get("status") == "failed":
                        out(f"    - {attempt.get('engine')}: "
                            f"{attempt.get('error_code')}")
        for evidence in run["evidence"]:
            ev_payload = evidence["payload"]
            status = "passed" if ev_payload.get("passed") else "FAILED"
            out(f"- Verification {status} at head "
                f"`{ev_payload.get('head_commit')}`:")
            for observation in ev_payload.get("observations") or []:
                argv = observation.get("argv") or []
                out(f"    - `{' '.join(str(a) for a in argv)}` → "
                    f"exit {observation.get('exit_code')} "
                    f"({observation.get('duration_ms')}ms)")
        out(render_host_proof_failures(run.get("host_proof_failures") or []))
        for review in run["reviews"]:
            rv = review["payload"]
            verdict = "approved" if rv.get("approve") else "BLOCKED"
            reviewer = rv.get("reviewer_engine") or "no reviewer"
            if is_shadow_review(rv):
                # Never renderable as a delivery verdict: this reviewer has no
                # blocking power and decided nothing about this mission.
                out(f"- Shadow review (NON-BINDING, decided nothing): "
                    f"{verdict} by {rv.get('reviewer_model') or reviewer}")
                for blocker in rv.get("blockers") or []:
                    out(f"    - non-binding concern: {blocker}")
                continue
            requested = rv.get("requested_reviewer_engine") or "automatic order"
            fallback = (f" (fallback from {rv['fallback_from']})"
                        if rv.get("fallback_from") else "")
            out(f"- Review {verdict}: requested {requested}; actual {reviewer}{fallback}")
            for blocker in rv.get("blockers") or []:
                out(f"    - blocker: {blocker}")
        for pr in run["pull_requests"]:
            pr_payload = pr["payload"]
            out(f"- Pull request #{pr_payload.get('number')}: "
                f"{pr_payload.get('url')} (head "
                f"`{pr_payload.get('head_commit')}`)")
        out("")

    out("## Delivery receipts")
    out("")
    if not pack["receipts"]:
        out("- None recorded.")
    for receipt in pack["receipts"]:
        rp = receipt["payload"]
        extra = f" sha `{rp.get('sha')}`" if rp.get("sha") else ""
        delegated = (f" (delegated by {rp.get('delegated_by')})"
                     if rp.get("delegated_by") else "")
        out(f"- {rp.get('effect')}: {rp.get('url')}{extra}{delegated}")
        if rp.get("assurance") == "historical_merge_with_review_gap":
            gap = rp.get("review_gap") or {}
            actions = gap.get("github_actions") or {}
            out("- **Historical review gap:** the binding review covered "
                f"`{gap.get('reviewed_head')}`, not merged PR head "
                f"`{gap.get('observed_pr_head')}`.")
            out(f"    - Base-sync parents: "
                f"`{'`, `'.join(str(value) for value in gap.get('parents') or [])}`")
            out(f"    - Exact-head GitHub CI: {actions.get('workflow')} / "
                f"{actions.get('job')} succeeded in run "
                f"[{actions.get('run_id')}]({actions.get('run_url')}) "
                f"before merge.")
            out(f"    - Contribution diff identity matched: "
                f"{str(bool(gap.get('contribution_equivalent'))).lower()}.")
            out(f"    - Residual risk: {rp.get('residual_risk')}")

    out("")
    out("## Cost")
    out("")
    usage = pack["usage"]
    out(f"- Observed tokens: {usage.get('observed_tokens')}")
    out(f"- Observed cost (USD): {usage.get('observed_cost_usd')}")
    out(f"- Records: {usage.get('record_count')} "
        f"(unknown tokens: {usage.get('unknown_token_records')}, "
        f"unknown cost: {usage.get('unknown_cost_records')})")

    out("")
    out("## Integrity")
    out("")
    chain = pack["integrity"]["chain"]
    health = "HEALTHY" if chain.get("healthy") else "BROKEN"
    claim = pack["integrity"].get("claim") or evidence_claim(
        chain_healthy=bool(chain.get("healthy")))
    out(f"- Evidence level: **{claim['level']}**")
    out(f"- Graph hash chain: **{health}** "
        f"({chain.get('checked_count')} checked, "
        f"{chain.get('grandfathered_count')} grandfathered)")
    out(f"- Nodes included: {pack['integrity']['included_node_count']}")
    out("")
    out("| node | type | chain hash |")
    out("| --- | --- | --- |")
    for info in pack["integrity"]["nodes"]:
        out(f"| `{info['id']}` | {info['type']} | "
            f"`{info['chain_hash'] or '(grandfathered)'}` |")
    out("")
    return "\n".join(lines)


def verification_seam_trace(
    *,
    lane: str,
    events: tuple | list = (),
    truncated: bool = False,
    omitted_count: int | None = 0,
    malformed_count: int = 0,
) -> dict | None:
    """Build the optional bounded trace attached to one verification observation.

    Returns None when the lane produced no trusted events and no truncation or
    malformed-record disclosure, so the Evidence payload keeps its prior shape.
    """
    return lane_trace_payload(
        lane=lane, events=events, truncated=truncated,
        omitted_count=omitted_count, malformed_count=malformed_count,
    )


def attach_observation_seam_trace(
    observation: Mapping, trace: Mapping | None,
) -> dict:
    """Copy an observation dict, adding ``seam_trace`` only when present."""
    attached = dict(observation)
    if trace:
        attached["seam_trace"] = dict(trace)
    else:
        attached.pop("seam_trace", None)
    return attached
