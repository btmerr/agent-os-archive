"""Consumer-facing Build projections over the canonical Mission record.

The workflow reducer remains the lifecycle authority.  This module is the
single server-side translation from that operational language into the six
Build states used by Work / Builds / Library clients.
"""

from __future__ import annotations

from .build_delivery import source_work

from datetime import datetime
import re
from typing import TYPE_CHECKING, Any, Iterable, Mapping
from urllib.parse import quote

from . import product_core
from .execution_admission import with_runtime_events
from .intent_trace import project_intent_trace
from .product_copy import build_message, consumer_title
from .product_core import ProductError
from .projections import project_stage_progress
from .service import MissionPageError, MissionService, ServiceError

if TYPE_CHECKING:
    from .storage.project_graph import ProjectGraph


BUILDING = product_core.BUILD_STATE_LABELS[product_core.BUILDING]
NEEDS_YOU = product_core.BUILD_STATE_LABELS[product_core.NEEDS_YOU]
READY_TO_REVIEW = product_core.BUILD_STATE_LABELS[product_core.READY_TO_REVIEW]
FINISHED = product_core.BUILD_STATE_LABELS[product_core.FINISHED]
COULD_NOT_FINISH = product_core.BUILD_STATE_LABELS[
    product_core.COULD_NOT_FINISH]
STOPPED = product_core.BUILD_STATE_LABELS[product_core.STOPPED]
_CLOSED_WITHOUT_MERGE = (
    "The delivered pull request was closed without merging."
)

PRODUCT_STATES = tuple(
    product_core.BUILD_STATE_LABELS[key] for key in product_core.PRODUCT_STATES)
BUILD_DEFAULT_LIMIT = product_core.DEFAULT_LIMIT
BUILD_MAX_LIMIT = product_core.MAX_LIMIT


class BuildProductError(ProductError):
    pass


def _repository(record: Mapping[str, Any]) -> dict[str, str | None]:
    mission = record.get("mission")
    payload = mission if isinstance(mission, Mapping) else {}
    value = payload.get("repository") or record.get("repository")
    repository = value if isinstance(value, Mapping) else {}
    return product_core.repository(
        repository.get("root"), repository.get("slug"))


def _resolved_decisions(
    decisions: Iterable[Mapping[str, Any]],
    graph: ProjectGraph | None = None,
) -> dict[str, Mapping[str, Any]]:
    return product_core.resolve_open_decisions(
        decisions,
        is_superseded=(
            lambda decision_id: bool(graph.neighbors(
                decision_id, edge_type="supersedes", direction="in"))
            if graph is not None else None
        ),
    )


def product_state(
    record: Mapping[str, Any],
    *,
    open_decision: Mapping[str, Any] | None = None,
) -> str:
    """Return the one truthful product state for a Mission projection.

    ``open_decision`` must be a live Decision resolved from
    ``service.open_decisions()`` - a genuine open-decision trigger, not a
    raw lifecycle state. This is the rule the work-canvas-builds design
    authority endorses (see product_core.build_state).
    """
    key = product_core.build_state(
        raw_state=record.get("state"),
        displayed_state=record.get("displayed_state") or record.get("state"),
        merged=bool(record.get("merged")),
        open_decision=open_decision,
    )
    from .build_delivery import endpoint
    receipt = record.get('outcome_receipt') or {}
    requested = (receipt.get('requested_delivery') or {}).get('endpoint') or endpoint(record.get('mission') or {})
    if product_core.BUILD_STATE_LABELS[key] == FINISHED and requested == 'live' and receipt.get('claims', {}).get('deployed', {}).get('status') != 'confirmed':
        return READY_TO_REVIEW
    return product_core.BUILD_STATE_LABELS[key]


def _start_waiting(record: Mapping[str, Any]) -> bool:
    admission = record.get("admission")
    payload = admission if isinstance(admission, Mapping) else {}
    return (
        str(record.get("state") or "").upper() == "APPROVED"
        and payload.get("status") == "queued"
    )


#: The exact reason the native pipeline-recovery answer records when the
#: owner defers (``agentos.storage.pipeline_choices.PAUSED``). The reducer
#: keeps such a Build in VERIFYING or REVIEWING, but nothing is running:
#: no stage restarts until the owner authorizes one attempt.
PIPELINE_PAUSED_REASON = (
    "Pipeline recovery remains paused by your choice; no stage will run "
    "automatically."
)
PAUSED_LABEL = "Paused"
_PIPELINE_PAUSED_STATES = frozenset({"VERIFYING", "REVIEWING"})


def _pipeline_paused(record: Mapping[str, Any]) -> bool:
    """True only while the owner's recorded pause is still the current fact.

    Once the pipeline advances past the paused stage, the persisted text is
    history: a stale reason must never relabel an advanced or terminal
    Build, exactly as queue-admission provenance must not.
    """
    return (
        str(record.get("state") or "").upper() in _PIPELINE_PAUSED_STATES
        and _human_text(record.get("blocked_reason")) == PIPELINE_PAUSED_REASON
    )


def _activity_label(state: str, record: Mapping[str, Any]) -> str:
    """Distinguish an approved wait from active Building work."""
    if state == BUILDING and _pipeline_paused(record):
        # An activity label, not a seventh product state: the Build is still
        # Building in the ladder, and nothing about it needs you right now.
        return PAUSED_LABEL
    if state == BUILDING and str(record.get("state") or "").upper() == "APPROVED":
        return (
            "Waiting to start" if _start_waiting(record)
            else "Ready to start"
        )
    return state


_QUEUE_ADMISSION_PREFIX = "queued:"


def _is_queue_admission_text(text: str) -> bool:
    """True for the admission controller's raw capacity/engine/repository/
    lease diagnostics - never authored for a consumer to read."""
    return text.strip().casefold().startswith(_QUEUE_ADMISSION_PREFIX)


def _current_blocked_reason(record: Mapping[str, Any]) -> str | None:
    """The persisted blocked reason, but only when it is still current.

    Queue-admission provenance is only ever a genuine blocker while this
    Build is actually waiting in the admission queue right now - per its
    raw lifecycle state and live admission context, exactly the signal
    ``_start_waiting`` already resolves. Once a Build leaves that wait, by
    starting, finishing, or stopping, any queue-admission text left behind
    in the persisted field is history, not something to work around.
    """
    text = _human_text(record.get("blocked_reason"))
    if text and _is_queue_admission_text(text) and not _start_waiting(record):
        return None
    if text == PIPELINE_PAUSED_REASON and not _pipeline_paused(record):
        return None
    return text


def _state_detail(state: str, record: Mapping[str, Any]) -> str:
    if state == BUILDING:
        if _pipeline_paused(record):
            # No active-progress claim: the recorded pause is the fact.
            return PIPELINE_PAUSED_REASON
        if str(record.get("state") or "").upper() == "APPROVED":
            if _start_waiting(record):
                return "Approval is recorded. Waiting for Agent OS to start this Build."
            return "Approval is recorded. This Build is ready to start."
        return "Agent OS is moving this Build forward."
    if state == NEEDS_YOU:
        return "Your direction is needed before this Build can continue."
    if state == READY_TO_REVIEW:
        if record.get('state') == 'MERGED':
            return 'The code is merged. Requested publication is still required.'
        recovery = record.get("recovery_hint")
        hint = recovery if isinstance(recovery, Mapping) else {}
        reason = _human_text(hint.get("reason"))
        if reason and reason.startswith("GitHub reports"):
            return reason
        return "A delivered change is ready to review."
    if state == FINISHED:
        from .completion_view import summary
        if completion := summary(record.get("outcome_receipt")):
            return completion["summary"]
        if str(record.get("state") or "").upper() == "ALREADY_SATISFIED":
            return "Agent OS verified that the requested outcome already held."
        return "The result is recorded as merged."
    if state == STOPPED:
        if _is_closed_without_merge(record):
            return _CLOSED_WITHOUT_MERGE
        return "This Build was stopped."
    blocked = _current_blocked_reason(record)
    return blocked or "This Build ended without a finished result."


def _human_text(value: object) -> str | None:
    """Turn typed recovery payloads into concise consumer-safe guidance."""
    if value in (None, "", [], {}):
        return None
    if isinstance(value, str):
        return value.strip() or None
    if isinstance(value, Mapping):
        for key in ("message", "detail", "reason", "hint", "description"):
            text = _human_text(value.get(key))
            if text:
                return text
        code = str(value.get("code") or "").replace("_", " ").replace(".", " ")
        return code.strip().capitalize() or None
    if isinstance(value, (list, tuple)):
        parts = [text for item in value if (text := _human_text(item))]
        return "; ".join(parts) or None
    return str(value)


def _is_closed_without_merge(record: Mapping[str, Any]) -> bool:
    """Recognize the shared receipt projected from exact closure evidence."""
    receipt = record.get("outcome_receipt")
    return (
        record.get("closed_without_merge") is True
        or (
            isinstance(receipt, Mapping)
            and receipt.get("overall") == "stopped"
        )
    )


def project_build_summary(
    record: Mapping[str, Any],
    *,
    open_decision: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Normalize one mission collection row for a Builds list."""
    mission_id = str(record.get("mission_id") or "")
    mission_ref = record.get("mission_ref")
    ref = mission_ref if isinstance(mission_ref, Mapping) else {}
    source_title = str(
        record.get("goal") or ref.get("label") or mission_id or "Build")
    title = consumer_title(source_title, fallback="Build")
    state = product_state(record, open_decision=open_decision)
    start_waiting = open_decision is None and _start_waiting(record)
    return {
        "id": mission_id,
        "title": title,
        "repository": _repository(record),
        "state": state,
        "activity_label": _activity_label(state, record),
        "state_detail": _state_detail(state, record),
        "start_waiting": start_waiting,
        "needs_you": state == NEEDS_YOU,
        "updated_at": record.get("updated_at"),
        "source_work_id": record.get("source_work_id"),
        "superseded_by": str(record.get("superseded_by") or "") or None,
    }


_FOLDABLE_STATES = frozenset({STOPPED, COULD_NOT_FINISH})


def _lineage_terminal(
    row: Mapping[str, Any], by_id: Mapping[str, Mapping[str, Any]],
) -> Mapping[str, Any] | None:
    """Follow ``superseded_by`` inside one page to the row that stays on top.

    Returns None when the chain leaves the page (or loops), so the caller
    keeps the row as a truthful top-level Build.
    """
    seen = {str(row.get("id"))}
    current = row
    while True:
        successor = by_id.get(str(current.get("superseded_by") or ""))
        if successor is None or str(successor.get("id")) in seen:
            return None
        seen.add(str(successor.get("id")))
        if successor.get("state") in _FOLDABLE_STATES and by_id.get(
                str(successor.get("superseded_by") or "")) is not None:
            current = successor
            continue
        return successor


def fold_build_lineage(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Fold earlier attempts under their successor, page-locally and read-only.

    A row folds only when it records ``superseded_by``, its own state is
    Stopped or Couldn't finish, and the successor chain ends at a row in
    this page. A Couldn't-finish husk additionally requires that terminal
    row to be Finished (landed content). Folded rows keep their own state
    and detail; the terminal row gains ``lineage`` with a count and the
    folded rows oldest first. Every other row is returned unchanged.
    """
    by_id = {str(row.get("id")): row for row in rows if row.get("id")}
    folded_under: dict[str, list[dict[str, Any]]] = {}
    folded_ids: set[str] = set()
    for row in rows:
        if row.get("state") not in _FOLDABLE_STATES or not row.get("superseded_by"):
            continue
        terminal = _lineage_terminal(row, by_id)
        if terminal is None:
            continue
        if row.get("state") == COULD_NOT_FINISH and terminal.get("state") != FINISHED:
            continue
        folded_under.setdefault(str(terminal.get("id")), []).append(row)
        folded_ids.add(str(row.get("id")))
    result = []
    for row in rows:
        row_id = str(row.get("id"))
        if row_id in folded_ids:
            continue
        attempts = folded_under.get(row_id)
        if attempts:
            attempts = sorted(
                attempts, key=lambda item: (str(item.get("updated_at") or ""),
                                            str(item.get("id"))))
            row = {**row, "lineage": {"count": len(attempts), "builds": attempts}}
        result.append(row)
    return result


def _current_action(
    decision: Mapping[str, Any] | None,
) -> dict[str, Any] | None:
    if decision is None:
        return None
    options = [str(option) for option in decision.get("options") or []]
    normalized = {option.strip().lower() for option in options}
    pipeline = decision.get("kind") == "pipeline_recovery"
    if "approve" in normalized:
        title = "Review Build"
    elif pipeline:
        # Continuation is conditional, so the heading must not promise it.
        title = "Decide how to continue this Build"
    elif normalized & {"resume", "retry"}:
        title = "Resume Build"
    elif "revise" in normalized:
        title = "Revise Build"
    elif "defer" in normalized:
        title = "Defer Build"
    else:
        title = "Review decision"
    labels = dict(decision.get("option_labels") or {})
    effects = dict(decision.get("option_effects") or {})
    question = decision.get("question")
    if pipeline:
        # Cards recorded before this copy existed stay untouched in the
        # graph; every reader still sees the current, truthful contract.
        from .delivery_cards import PIPELINE_QUESTION, pipeline_copy
        current_labels, current_effects = pipeline_copy(options)
        labels.update(current_labels)
        effects.update(current_effects)
        if "resume" in normalized:
            question = PIPELINE_QUESTION
    return {
        "decision_id": decision.get("decision_id"),
        "title": title,
        "question": question,
        "why_now": decision.get("why_now"),
        "options": options,
        "option_labels": labels,
        "option_effects": effects,
        "default": decision.get("default"),
    }


def _canonical_specification(
    mission: Mapping[str, Any],
    approval_digest: object,
) -> dict[str, Any]:
    """Expose and validate the complete canonical digest-bound specification."""
    from .criterion_proof import requirements
    specification = {
        key: mission.get(key)
        for key in (
            "outcome",
            "included_scope",
            "excluded_scope",
            "success_criteria",
            "writable_paths",
            "verification_commands",
            "network",
            "limits",
        )
    }
    problems: list[str] = []
    if mission.get('protected_acceptance') is not None:
        specification['protected_acceptance']=mission['protected_acceptance']
        from .protected_acceptance import validate_reference
        try:validate_reference(specification['protected_acceptance'])
        except (ValueError,TypeError):problems.append('protected_acceptance')
    if not isinstance(specification["outcome"], str) \
            or not specification["outcome"].strip():
        problems.append("outcome")
    for key in (
        "included_scope", "excluded_scope", "success_criteria",
        "writable_paths",
    ):
        value = specification[key]
        if not isinstance(value, list) or any(
                not isinstance(item, str) for item in value):
            problems.append(key)
        elif key == "writable_paths" and not value:
            problems.append(key)
    commands = specification["verification_commands"]
    if not isinstance(commands, list) or not commands or any(
            not isinstance(command, list) or not command
            or any(not isinstance(argument, str) for argument in command)
            or not command[0]
            for command in commands if isinstance(commands, list)):
        problems.append("verification_commands")
    if not isinstance(specification["network"], bool):
        problems.append("network")
    if not isinstance(approval_digest, str) or not approval_digest.strip():
        problems.append("approval_digest")
    repository = mission.get("repository")
    base_commit = (
        repository.get("base_commit")
        if isinstance(repository, Mapping) else None
    )
    if not isinstance(base_commit, str) or not base_commit.strip():
        problems.append("repository.base_commit")
    limits = specification["limits"]
    if not isinstance(limits, Mapping):
        problems.append("limits")
    else:
        for key in ("timeout_seconds", "max_files", "max_diff_lines"):
            value = limits.get(key)
            if isinstance(value, bool) or not isinstance(value, (int, float)) \
                    or value <= 0:
                problems.append(f"limits.{key}")
    return {
        **specification,
        "proof_requirements": requirements(mission),
        "approval_digest": approval_digest,
        "base_commit": base_commit,
        "complete": not problems,
        "problems": problems,
    }


def _chronology(events: object) -> list[dict[str, Any]]:
    if not isinstance(events, list):
        return []
    current_attempt_start = max((
        index for index, event in enumerate(events)
        if isinstance(event, Mapping)
        and str(event.get("kind") or event.get("type") or "").lower()
        == "run.started"
    ), default=None)
    attempt_events = (
        events[current_attempt_start:]
        if current_attempt_start is not None else events
    )
    event_kinds = {
        str(event.get("kind") or event.get("type") or "").lower()
        for event in attempt_events if isinstance(event, Mapping)
    }
    rows = []
    seen_milestones: set[tuple[str, str]] = set()
    for index, event in enumerate(events):
        if not isinstance(event, Mapping):
            continue
        kind = str(event.get("kind") or event.get("type") or "").lower()
        if kind == "workflow.transition":
            if (
                event.get("prior_state") == "SPEC_READY"
                and event.get("state") == "APPROVED"
                and event.get("trigger") == "approve"
                and event.get("input_kind") == "command"
            ):
                label = "Build approved"
                detail = "The exact Build specification was approved."
            elif (
                event.get("trigger") == "launch"
                and "run.started" not in event_kinds
            ):
                label, detail = "Build started", "Work on this Build started."
            elif event.get("trigger") == "verify_begin":
                label = "Checks started"
                detail = "Agent OS began checking the completed change."
            elif (
                event.get("trigger") == "verification_failed"
                and "verification.claims_failed" not in event_kinds
            ):
                label = "Checks need attention"
                detail = "A required check did not pass."
            elif event.get("trigger") == "delivery_closed":
                label = "Result closed"
                detail = _CLOSED_WITHOUT_MERGE
            else:
                continue
        elif kind == "run.started":
            label, detail = "Build started", "Work on this Build started."
        elif kind == "run.finished":
            if (
                "harness.committed" in event_kinds
                or "manifest.observed" in event_kinds
            ):
                continue
            if event.get("status") == "succeeded":
                label = "Build work completed"
                detail = "The completed change was ready for checks."
            else:
                continue
        elif kind == "harness.committed":
            if "manifest.observed" in event_kinds:
                continue
            label = "Change prepared"
            detail = "The completed change was saved for checks."
        elif kind == "manifest.observed":
            summary = event.get("summary")
            total = summary.get("total") if isinstance(summary, Mapping) else None
            count = (
                total if isinstance(total, int) and not isinstance(total, bool)
                and total >= 0 else None
            )
            label = "Change prepared"
            detail = (
                f"{count} changed {'file was' if count == 1 else 'files were'}"
                " recorded for checks."
                if count is not None
                else "The changed files were recorded for checks."
            )
        elif kind == "verification.claims_failed":
            findings = event.get("findings")
            count = len(findings) if isinstance(findings, list) else None
            label = "Checks need attention"
            detail = (
                "A required documentation check did not pass."
                if count == 1
                else f"{count} required documentation checks did not pass."
                if count is not None
                else "A documentation claim could not be verified."
            )
        elif kind == "overseer.checkpoint_observed":
            if event.get("enabled") is not True:
                continue
            label = "Progress checkpoint reached"
            detail = "The Build reached an in-progress checkpoint."
        elif kind in {
            "overseer.checkpoint_reviewed",
            "overseer.shadow_reviewed",
        }:
            label, detail = "Review recorded", "An independent review was recorded."
        elif kind == "delivery.draft_pr":
            label, detail = "Result ready", "A reviewable result was delivered."
        elif kind in {"delivery.merge_observed", "delivery.merged"}:
            label, detail = "Result merged", "The delivered result was merged."
        else:
            continue
        if (
            current_attempt_start is not None
            and index < current_attempt_start
            and label != "Build approved"
        ):
            continue
        milestone = (label, detail)
        if milestone in seen_milestones:
            continue
        seen_milestones.add(milestone)
        rows.append({
            "at": event.get("at") or event.get("created_at"),
            "label": label,
            "detail": detail,
        })
    dated = iter(sorted(
        (row for row in rows if row["at"]),
        key=lambda row: str(row["at"]),
    ))
    rows = [
        next(dated) if row["at"] else row
        for row in rows
    ]
    return rows


def _claim_status(receipt: Mapping[str, Any], name: str) -> str:
    claims = receipt.get("claims") if isinstance(receipt, Mapping) else None
    return product_core.claim_status(claims, name)


def _owner_acceptance_status(detail, trace=None):
    """The canonical receipt filters result bindings; trace defaults are not evidence."""
    receipt = detail.get("outcome_receipt") or {}
    if detail.get("superseded_by") or receipt.get("overall") == "superseded":
        return "not_recorded"
    status = _claim_status(receipt, "owner_accepted")
    if (trace or {}).get("owner_acceptance", {}).get("status") == "failed":
        return "failed"
    return status


def _outcome_receipt_projection(
    detail: Mapping[str, Any],
    state: str,
) -> dict[str, Any] | None:
    """Expose the shared receipt without promoting one proof claim to another."""
    if state not in {FINISHED, COULD_NOT_FINISH}:
        return None
    value = detail.get("outcome_receipt")
    receipt = value if isinstance(value, Mapping) else {}
    mission_value = detail.get("mission")
    mission = mission_value if isinstance(mission_value, Mapping) else {}
    requested = _human_text(
        receipt.get("requested_outcome")
        or mission.get("outcome")
        or detail.get("goal")
    )
    pull_request_url = _human_text(detail.get("pull_request_url"))
    delivered = (
        "The requested outcome already held on the approved base; no change "
        "or pull request was needed."
        if receipt.get("overall") == "already_satisfied"
        else "A delivered change was merged."
        if _claim_status(receipt, "merged") == "confirmed"
        else "A pull request was delivered."
        if _claim_status(receipt, "pull_request") == "confirmed"
        else "A candidate result was produced."
        if _claim_status(receipt, "candidate") == "confirmed"
        else "No delivered result is recorded."
    )
    from .completion_view import summary
    completion = summary(receipt)
    if receipt.get("overall") == "already_satisfied" and completion and not completion["complete"]:
        delivered = completion["summary"]
    levels = (
        ("candidate", "Candidate", "candidate"),
        ("pull_request", "Pull request", "pull_request"),
        ("merged", "Merged", "merged"),
        ("deployed", "Deployed", "deployed"),
        ("verified", "Verified", "verified"),
        ("reviewed", "Reviewed", "independently_reviewed"),
        ("accepted", "Accepted", "owner_accepted"),
    )
    proof_levels = product_core.claim_levels(receipt.get("claims"), levels)
    next(row for row in proof_levels if row["key"] == "accepted")["status"] = _owner_acceptance_status(detail)
    return {
        "asked": requested,
        "delivered": delivered,
        "delivery_url": pull_request_url,
        "proof_levels": proof_levels,
    }


def _review_independence(
    mission: Mapping[str, Any],
    review: Mapping[str, Any],
) -> str:
    mix_value = mission.get("engine_mix")
    mix = mix_value if isinstance(mix_value, Mapping) else {}
    execution_engine = str(
        mix.get("execution") or mission.get("engine") or ""
    ).strip().casefold()
    reviewer_engine = str(
        review.get("reviewer_engine") or ""
    ).strip().casefold()
    if not execution_engine or not reviewer_engine:
        return "unknown"
    return (
        "independent"
        if execution_engine != reviewer_engine
        else "same_engine"
    )


def _approval_recorded(detail: Mapping[str, Any]) -> bool:
    """Recognize only the durable digest-bound approval transition."""
    events = detail.get("events")
    if not isinstance(events, list):
        return False
    return any(
        isinstance(event, Mapping)
        and event.get("kind") == "workflow.transition"
        and event.get("prior_state") == "SPEC_READY"
        and event.get("state") == "APPROVED"
        and event.get("trigger") == "approve"
        and event.get("input_kind") == "command"
        for event in events
    )


def _fast_path_skip_metadata(
    evidence: Mapping[str, Any],
    events: object,
) -> dict[str, Any] | None:
    """The single reader of fast-path skip truth.

    The Evidence.skipped dict is canonical for every write since
    unification; it wins outright when present. Only pre-unification graph
    rows - written before that dict existed - fall back to the legacy
    workflow.fast_path Event encoding. Shared by service.MissionService and
    this module so skip truth is derived exactly once.
    """
    skipped_value = evidence.get("skipped")
    if isinstance(skipped_value, Mapping) and skipped_value:
        return dict(skipped_value)
    fast_path = next((
        event for event in events
        if isinstance(event, Mapping)
        and event.get("kind") == "workflow.fast_path"
    ), None) if isinstance(events, list) else None
    if fast_path is None:
        return None
    verification_skipped = fast_path.get("verification") == "skipped"
    review_skipped = fast_path.get("review") == "skipped"
    if not verification_skipped and not review_skipped:
        return None
    skipped: dict[str, Any] = {}
    if verification_skipped:
        skipped["verification"] = True
    if review_skipped:
        skipped["review"] = True
    skipped.setdefault("reason", "workflow.mode=fast")
    return skipped


def _verification_projection(
    evidence: object,
    events: object,
) -> dict[str, Any] | None:
    """Never expose a skipped fast-path sentinel as a passing verification."""
    verification = dict(evidence) if isinstance(evidence, Mapping) else {}
    skipped = _fast_path_skip_metadata(verification, events)
    if skipped and skipped.get("verification") is True:
        verification.update({
            "passed": None,
            "commands": 0,
            "skipped": skipped,
        })
    return verification or None


def _candidate_revision(
    detail: Mapping[str, Any],
    evidence: object,
    review: object,
    events: object,
) -> str | None:
    """Resolve the strongest recorded identity for the delivered candidate."""
    def revision(value: object) -> str | None:
        return value.strip() if isinstance(value, str) and value.strip() else None

    for value in (detail.get("candidate_head"), detail.get("head_commit")):
        if resolved := revision(value):
            return resolved
    if isinstance(review, Mapping):
        if resolved := revision(review.get("head_commit")):
            return resolved
    if isinstance(evidence, Mapping):
        if resolved := revision(evidence.get("head_commit")):
            return resolved
    if isinstance(events, list):
        for event in reversed(events):
            if not isinstance(event, Mapping):
                continue
            kind = event.get("kind")
            value = (
                event.get("head")
                if kind == "harness.committed"
                else event.get("head_commit")
                if kind in {"manifest.observed", "workflow.fast_path"}
                else None
            )
            if resolved := revision(value):
                return resolved
    return None


def _project_execution_controls(
    admission: Mapping[str, Any],
) -> list[dict[str, Any]]:
    raw_controls = admission.get("controls")
    source = raw_controls if isinstance(raw_controls, list) else []
    return [{
        "key": str(item.get("key") or "control"),
        "label": str(item.get("label") or "Execution control"),
        "status": str(item.get("status") or "unavailable"),
        "required": item.get("required") is True,
        "reason": _human_text(item.get("reason")),
    } for item in source if isinstance(item, Mapping)]


def _execution_controls_summary(
    admission: Mapping[str, Any], controls: list[dict[str, Any]],
) -> tuple[str, str]:
    required = [item for item in controls if item["required"]]
    failed = [item for item in required if item["status"] != "passed"]
    status = "failed" if failed else "confirmed" if controls else "not_recorded"
    detail = "; ".join(
        f"{item['label']}: {str(item['status']).replace('_', ' ')}"
        for item in controls)
    if admission.get("enforced") is True:
        return status, (
            f"{len(required) - len(failed)} of {len(required)} required "
            f"launch controls passed. {detail}")
    if controls:
        return status, (
            "Launch controls were observed without changing this workflow's "
            f"admission behavior. {detail}")
    return status, "No launch-specific control receipt is recorded yet."


def _execution_controls_stage(detail: Mapping[str, Any]) -> dict[str, Any]:
    admission_value = detail.get("execution_admission")
    events_value = detail.get("events")
    events = events_value if isinstance(events_value, list) else []
    admission = with_runtime_events(
        admission_value if isinstance(admission_value, Mapping) else None,
        [event for event in events if isinstance(event, Mapping)]) or {}
    controls = _project_execution_controls(admission)
    status, summary = _execution_controls_summary(admission, controls)
    return {
        "key": "execution_controls", "title": "Execution controls",
        "status": status, "summary": summary, "controls": controls,
    }


def _proof_spine(
    detail: Mapping[str, Any],
    mission: Mapping[str, Any],
    specification: Mapping[str, Any],
    *,
    awaiting_approval: bool,
) -> list[dict[str, Any]]:
    """Build the stable consumer chronology without leaking evidence IDs."""
    receipt_value = detail.get("outcome_receipt")
    receipt = receipt_value if isinstance(receipt_value, Mapping) else {}
    evidence = detail.get("evidence")
    review_value = detail.get("review")
    review = review_value if isinstance(review_value, Mapping) else {}
    events_value = detail.get("events")
    events = events_value if isinstance(events_value, list) else []
    verification = _verification_projection(evidence, events) or {}
    recovery_value = detail.get("recovery_hint")
    recovery = recovery_value if isinstance(recovery_value, Mapping) else {}
    pull_request_url = detail.get("pull_request_url")
    skipped = _fast_path_skip_metadata(verification, events) or {}
    verification_skipped = skipped.get("verification") is True
    review_skipped = skipped.get("review") is True
    review_independence = _review_independence(mission, review)
    review_verdict = str(review.get("verdict") or "").lower()
    review_approved = bool(
        review.get("approve") is True
        or review_verdict in {"approve", "approved", "pass", "passed"}
    )

    requested_outcome = (
        mission.get("outcome")
        or receipt.get("requested_outcome")
        or mission.get("goal")
        or detail.get("goal")
    )
    raw_state = str(detail.get("state") or "").upper()
    start_waiting = raw_state == "APPROVED" and _start_waiting(detail)
    merged = bool(detail.get("merged")) or str(
        detail.get("displayed_state") or "").upper() == "MERGED"
    stopped = _is_closed_without_merge(detail)
    approval_status = (
        "confirmed" if _approval_recorded(detail)
        else "not_recorded"
    )
    verification_status = _claim_status(receipt, "verified")
    review_status = _claim_status(receipt, "independently_reviewed")
    delivery_status = _claim_status(receipt, "pull_request")
    merge_status = _claim_status(receipt, "merged")
    deploy_status = _claim_status(receipt, "deployed")
    if (
        review_status in {"confirmed", "failed"}
        and review_independence != "independent"
    ):
        review_status = "not_recorded"
    if not receipt:
        if verification:
            verification_status = (
                "confirmed" if verification.get("passed") is True
                else "failed" if verification.get("passed") is False
                else "not_recorded"
            )
        if review:
            review_status = (
                "confirmed"
                if review_independence == "independent" and review_approved
                else "failed"
                if review_independence == "independent"
                else "not_recorded"
            )
        if pull_request_url:
            delivery_status = "confirmed"

    unresolved = [
        text for value in receipt.get("unresolved_work") or []
        if (text := _human_text(value))
    ]
    risks = [
        text for value in receipt.get("residual_risk") or []
        if (text := _human_text(value))
    ]
    from .completion_view import gaps
    criterion_gaps = gaps(receipt)
    risks.extend(row["message"] for row in criterion_gaps)
    if (receipt.get("completion_certificate") or {}).get("blocking_review_refs"):
        risks.append("Independent review rejected this result.")
    # The shared receipt names missing claims as residual labels. The proof
    # spine already renders those claims once under Missing evidence.
    risks = [
        text for text in risks
        if text.casefold() not in {
            "verified", "independently reviewed", "deployed",
        }
    ]
    blocked = (
        None if merged or stopped or start_waiting
        else _current_blocked_reason(detail)
    )
    recovery_text = (
        None if merged or stopped or start_waiting
        else _human_text(recovery_value)
    )
    if blocked:
        unresolved.append(blocked)
    if recovery_text and not recovery_text.lower().startswith(
            "no recovery action"):
        unresolved.append(recovery_text)
    assessed_claims = (
        (
            ("verification", verification_status, verification_skipped),
            ("independent review", review_status, review_skipped),
            ("delivery", delivery_status, False),
        )
        if raw_state == "DRAFT_READY" and not merged
        else (
            ("verification", verification_status, verification_skipped),
            ("independent review", review_status, review_skipped),
            ("merge", merge_status, False),
            ("deploy", deploy_status, False),
        )
    )
    missing = [
        label for label, status, skipped in assessed_claims
        if status == "not_recorded" and not skipped
    ]
    from .build_delivery import endpoint
    for key, status in (("merge", merge_status), ("deploy", deploy_status)):
        if endpoint(mission) in (("merged", "live") if key == "merge" else ("live",)) and status != "confirmed" and key not in missing:
            missing.append(key)
    failed_claim = any(
        status == "failed"
        for _, status, _ in assessed_claims
    )
    risk_status = "failed" if unresolved or failed_claim else (
        "not_recorded" if risks or missing else "confirmed"
    )
    return [
        {
            "key": "requested_outcome", "title": "Requested outcome",
            "status": "confirmed" if requested_outcome else "not_recorded",
            "summary": _human_text(requested_outcome),
        },
        {
            "key": "specification", "title": "Build specification",
            "status": approval_status,
            "summary": (
                "Awaiting approval for this digest-bound specification."
                if awaiting_approval else
                "Approved as the digest-bound specification."
                if approval_status == "confirmed" else
                "Approval binding is not recorded yet."
            ),
            "specification": dict(specification),
        },
        _execution_controls_stage(detail),
        {
            "key": "verification", "title": "Verification",
            "status": verification_status,
            "summary": (
                "Verification was skipped."
                if verification_status == "not_recorded"
                and verification_skipped
                else _human_text(
                    verification.get("summary")
                    or verification.get("result")
                    or (
                        "Checks passed."
                        if verification_status == "confirmed"
                        and verification.get("passed") is True
                        else "Checks failed."
                        if verification_status == "failed"
                        and verification.get("passed") is False
                        else None
                    )
                )
            ),
            "timestamp": verification.get("at") or verification.get("created_at"),
        },
        {
            "key": "independent_review", "title": "Independent review",
            "status": review_status,
            "summary": (
                "Independent review was skipped."
                if review_status == "not_recorded" and review_skipped
                else (
                    "Binding review approved using the execution engine as "
                    "a recorded fallback; independent review is not recorded."
                )
                if (
                    review_status == "not_recorded"
                    and review_approved
                    and review_independence == "same_engine"
                )
                else (
                    "Reviewer identity is not recorded, so independent review "
                    "cannot be confirmed."
                )
                if (
                    review_status == "not_recorded"
                    and review
                    and review_independence == "unknown"
                )
                else _human_text(review.get("summary") or review.get("verdict"))
            ),
            "timestamp": review.get("at") or review.get("created_at"),
        },
        {
            "key": "delivery", "title": "Delivery",
            "status": delivery_status,
            "summary": (
                "A delivered change is recorded." if pull_request_url else None
            ),
            "url": pull_request_url,
        },
        {
            "key": "merge", "title": "Merge", "status": merge_status,
            "summary": (
                "The delivered change is recorded as merged."
                if merge_status == "confirmed" else None
            ),
        },
        {
            "key": "deploy", "title": "Deploy", "status": deploy_status,
            "summary": (
                "Deployment evidence is recorded."
                if deploy_status == "confirmed" else None
            ),
        },
        {
            "key": "unresolved_risk", "title": "Unresolved risk",
            "status": risk_status,
            "summary": (
                "No unresolved issue is recorded for this Build."
                if risk_status == "confirmed" else None
            ),
            "unresolved_work": list(dict.fromkeys(unresolved)),
            "residual_risk": list(dict.fromkeys(risks)),
            "missing_evidence": missing,
        },
    ]


def _result_action(
    state: str,
    proof_spine: Iterable[Mapping[str, Any]],
    delivery_url: object,
) -> dict[str, str] | None:
    """Offer navigation only for a healthy, reviewable delivered change."""
    url = str(delivery_url or "").strip()
    stages = {
        str(stage.get("key") or ""): stage
        for stage in proof_spine
    }
    if (
        state != READY_TO_REVIEW
        or not url.casefold().startswith(("https://", "http://"))
        or stages.get("delivery", {}).get("status") != "confirmed"
        or stages.get("unresolved_risk", {}).get("status") != "confirmed"
    ):
        return None
    return {
        "kind": "open_delivered_change",
        "label": "Open delivered change",
        "url": url,
    }


#: Server recovery actions this screen can offer: button label, the phase the
#: action repeats, and what the repeat leaves alone.
_RETRY_ACTIONS = {
    "retry_run": (
        "Retry Build", "run",
        "Retry Build runs the approved plan again from the start."),
    "retry_pipeline": (
        "Resume verification", "verification and review",
        "Resume verification repeats verification and review on the saved "
        "candidate. The run is not repeated."),
    "retry_delivery": (
        "Retry delivery", "delivery",
        "Retry delivery repeats only delivery. The run, verification, and "
        "review are not repeated."),
}

#: Ordered markers; the first category that matches the recorded text wins.
#: An uncertain external effect is checked before all of these.
_BLOCKED_MARKERS = tuple((category, re.compile("|".join(markers), re.I)) for category, markers in (
    ("approval_stale", (r"\bapproval\.[a-z_]+", r"access\.approval_missing",
                        r"candidate bounds changed since review", r"\bbase_moved\b")),
    ("scope_denied", (r"writable_paths\.violation", r"violates hard bounds",
                      r"structure_growth_budget_exceeded")),
    ("authentication_expired", (r"authentication", r"not_authenticated", r"credential")),
    ("quota_exhausted", (r"quota", r"capacity window", r"rate.limit", r"http_429")),
    ("service_offline", (r"remote\.observation_invalid", r"poll failed", r"unreachable",
                         r"supervisor died", r"process record missing", r"launch failed")),
    ("verification_failed", (r"verification failed", r"command_failed", r"missing_test_module",
                             r"pre-landing gate failed", r"criterion_unverified",
                             r"overseer blocked")),
))

#: What happened, then what needs attention, in owner language per category.
#: Needs attention says first what Agent OS will do, then what the owner can.
_BLOCKED_COPY = {
    "external_effect_uncertain": (
        "A step was interrupted before Agent OS could record its result. "
        "Agent OS cannot confirm whether the step took effect.",
        "Agent OS will not repeat that step until it re-reads the outcome. "
        "Treat the step as unconfirmed until then, and check the recorded "
        "evidence in the details below instead of repeating it yourself."),
    "approval_stale": (
        "Your approval no longer matches this Build. The plan, its bounds, "
        "or its base changed after you approved it.",
        "Agent OS will not reuse the old approval to run this Build. Revise "
        "the plan, then give the revised plan a new approval."),
    "scope_denied": (
        "The run went outside the approved scope. It changed files the plan "
        "did not allow, or grew the code past its size limit. Agent OS "
        "stopped it.",
        "Agent OS will not widen the scope on its own. Revise the plan to "
        "allow those changes, then give it a new approval."),
    "authentication_expired": (
        "A sign-in this Build relies on expired or was refused, so the work "
        "stopped.",
        "Agent OS will not start this work again on its own. Renew the "
        "sign-in for the service named in the details below, then use the "
        "next action to continue."),
    "quota_exhausted": (
        "A service hit its usage limit or rate limit while working on this "
        "Build, so the work paused.",
        "Agent OS will keep the work paused and will not repeat it on its "
        "own. Wait for the limit to reset, or add capacity, then use the "
        "next action to continue."),
    "service_offline": (
        "Agent OS lost contact with a service or process this Build relies "
        "on, so the work stopped.",
        "Agent OS will not repeat the stopped work on its own. Check that the "
        "service named in the details below is reachable, then use the next "
        "action to continue."),
    "verification_failed": (
        "A required check failed on the candidate change. Agent OS stopped "
        "before landing it.",
        "Agent OS will not land this change while the check fails. Fix the "
        "failing check, or revise the plan. The recorded reason below names "
        "what failed."),
    "unknown": (
        "This Build is blocked. Agent OS did not record a cause it can "
        "explain.",
        "Read the recorded reason in the details below to decide what to "
        "do next."),
}

_DIAGNOSTIC_CODE = re.compile(
    r"\s*([a-z][\w-]*(?:\.[\w-]+)+|[a-z][\w.-]*(?=:))", re.I)


def _blocked_category(text: str, hint: Mapping[str, Any]) -> str:
    interruption = hint.get("interruption")
    if isinstance(interruption, Mapping) and interruption.get("uncertain") is True:
        return "external_effect_uncertain"
    return next((category for category, pattern in _BLOCKED_MARKERS
                 if pattern.search(text)), "unknown")


def _blocked_next_action(
    category: str,
    action: str | None,
    decision: Mapping[str, Any] | None,
) -> dict[str, Any]:
    if category == "external_effect_uncertain":
        # Never offer a repeat: the first attempt may already have landed.
        return {"kind": "reconcile", "repeatable": False,
                "label": "Nothing repeats until Agent OS re-reads the outcome."}
    if action in _RETRY_ACTIONS:
        return {"kind": "recovery_action", "action": action,
                "label": _RETRY_ACTIONS[action][0]}
    if decision is not None:
        return {"kind": "decision", "decision_id": decision.get("decision_id"),
                "label": "Answer the open decision below."}
    if category in ("approval_stale", "scope_denied") or action == "replan":
        return {"kind": "replan",
                "label": "Revise the plan, then approve the new plan."}
    return {"kind": "not_recorded",
            "label": "Agent OS has not recorded a next step this screen can "
                     "take. Share the details below with support."}


def explain_recovery(
    detail: Mapping[str, Any],
    recovery: Mapping[str, Any],
    *,
    state: str,
    open_decision: Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Explain a blocked Build in owner language; None when nothing blocks.

    Pure: reads only recorded mission fields and the already-projected
    recovery. ``recovery['action']`` is the server's eligibility verdict;
    this never invents a retry, and an uncertain effect is never repeatable.
    """
    action = recovery.get("action")
    if state == FINISHED or _pipeline_paused(detail) or not (
            recovery.get("reason") or action):
        return None
    hint_value = detail.get("recovery_hint")
    hint = hint_value if isinstance(hint_value, Mapping) else {}
    blocked = detail.get("blocked_reason")
    blocked_code = blocked.get("code") if isinstance(blocked, Mapping) else None
    recorded = blocked if isinstance(blocked, str) else _human_text(blocked)
    text = " ".join(str(part) for part in (
        recovery.get("reason"), hint.get("reason"), hint.get("recovery_code"),
        blocked_code) if part)
    category = _blocked_category(text, hint)
    next_action = _blocked_next_action(category, action, open_decision)
    retry = (_RETRY_ACTIONS[action] if next_action["kind"] == "recovery_action"
             else None)
    url = str(detail.get("pull_request_url") or "")
    url = url if url.casefold().startswith(("https://", "http://")) else ""
    run_id = str(detail.get("run_id") or "")
    mission_id = str(detail.get("mission_id") or "")
    saved = [
        *(["The pull request stays as delivered."] if url else []),
        *(["The recorded run and its evidence stay saved."] if run_id else []),
    ] or ["The Build plan stays saved."]
    if category == "external_effect_uncertain":
        saved.append("Agent OS has not repeated the interrupted step.")
    elif retry:
        saved.append(retry[2])
    code_match = _DIAGNOSTIC_CODE.match(recorded or "")
    evidence = [
        *([{"kind": "pull_request", "label": "Delivered pull request", "url": url}]
          if url else []),
        *([{"kind": "run", "label": "Recorded run", "reference": run_id}]
          if run_id else []),
        *([{"kind": "explanation", "label": "Recorded Build explanation",
            "url": f"/api/v1/builds/{quote(mission_id, safe='')}/explanation"}]
          if mission_id else []),
    ]
    what_happened, needs_attention = _BLOCKED_COPY[category]
    return {
        "category": category,
        "what_happened": what_happened,
        "safe_work": " ".join(saved),
        "needs_attention": needs_attention,
        "next_action": next_action,
        "retry_repeats": retry[1] if retry else None,
        "diagnostic": {
            "code": (code_match.group(1) if code_match
                     else hint.get("recovery_code") or blocked_code or None),
            "recorded_reason": recorded,
            "recovery_action": action,
            "evidence": evidence,
        },
    }


_STATE_KEYS = {
    label: key for key, label in product_core.BUILD_STATE_LABELS.items()}
_MESSAGE_LEVELS = (
    ("candidate", "candidate"),
    ("verified", "verified"),
    ("reviewed", "independently_reviewed"),
    ("delivered", "pull_request"),
    ("merged", "merged"),
    ("deployed", "deployed"),
)


def _build_message(
    detail: Mapping[str, Any],
    view: Mapping[str, Any],
    *,
    accepted: str,
    remaining: Iterable[str] = (),
) -> dict[str, Any]:
    """Read receipt, delivery and payment route facts for build_message."""
    from .mission import mission_engine_mix
    from .payment_routes import engine_route
    receipt_value = detail.get("outcome_receipt")
    receipt = receipt_value if isinstance(receipt_value, Mapping) else {}
    delivery = receipt.get("requested_delivery")
    recorded = delivery.get("remaining") if isinstance(delivery, Mapping) else None
    levels = {key: _claim_status(receipt, claim) for key, claim in _MESSAGE_LEVELS}
    levels["accepted"] = accepted
    mission_value = detail.get("mission")
    mix = mission_engine_mix(
        mission_value if isinstance(mission_value, Mapping) else {})
    return build_message(
        state=_STATE_KEYS.get(view["state"]),
        levels=levels,
        still_needed=list(dict.fromkeys(
            [*(recorded if isinstance(recorded, list) else []), *remaining])),
        routes={slot: engine_route(mix.get(slot))["kind"]
                for slot in ("planning", "execution", "review")},
        recovery=view["recovery"]["explanation"],
    )


def project_build_detail(
    detail: Mapping[str, Any],
    *,
    open_decisions: Iterable[Mapping[str, Any]] = (),
    graph: ProjectGraph | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Create the Build detail reading order without dropping proof."""
    mission_id = str(detail.get("mission_id") or "")
    decision = _resolved_decisions(open_decisions, graph).get(mission_id)
    summary = project_build_summary(detail, open_decision=decision)
    mission = detail.get("mission")
    mission_payload = mission if isinstance(mission, Mapping) else {}
    repository = mission_payload.get("repository")
    if not isinstance(repository, Mapping):
        repository = detail.get("repository")
    repository_payload = repository if isinstance(repository, Mapping) else {}
    work_binding = mission_payload.get("work_binding")
    binding = work_binding if isinstance(work_binding, Mapping) else {}
    raw_state = str(detail.get("state") or "").upper()
    merged = bool(detail.get("merged")) or str(
        detail.get("displayed_state") or "").upper() == "MERGED"
    stopped = _is_closed_without_merge(detail)
    recovery_value = detail.get("recovery_hint")
    recovery_payload = (
        recovery_value if isinstance(recovery_value, Mapping) else {}
    )
    recovery_action = (
        None if merged or stopped else
        str(recovery_payload.get("recommended_action") or "") or None
    )
    start_waiting = decision is None and _start_waiting(detail)
    no_recovery_required = (
        merged or stopped or (
        recovery_action is None
        and str(recovery_payload.get("reason") or "").lower().startswith(
            "no recovery action"
        ))
    )
    evidence = detail.get("evidence")
    review = detail.get("review")
    events = detail.get("events")
    verification = _verification_projection(evidence, events)
    awaiting_approval = bool(
        decision is not None and "approve" in (decision.get("options") or [])
    )
    specification = _canonical_specification(
        mission_payload, detail.get("mission_digest"))
    proof_spine = _proof_spine(
        detail, mission_payload, specification,
        awaiting_approval=awaiting_approval)
    outcome_receipt = _outcome_receipt_projection(detail, summary["state"])
    engine = detail.get("engine") or mission_payload.get("engine")
    routing = mission_payload.get("routing")
    routing_payload = routing if isinstance(routing, Mapping) else {}
    risk_tier = routing_payload.get("risk_tier")
    stage_progress = project_stage_progress(
        graph,
        mission_id=mission_id,
        state=raw_state,
        engine=str(engine) if engine not in (None, "") else None,
        risk_tier=str(risk_tier) if risk_tier not in (None, "") else None,
        repository_root=str(repository_payload.get("root") or "") or None,
        now=now,
    )
    recovery = {
        "reason": (
            None if merged or stopped or start_waiting
            else _current_blocked_reason(detail)
        ),
        "hint": None if no_recovery_required else _human_text(recovery_value),
        **({"action": recovery_action} if recovery_action else {}),
    }
    recovery["explanation"] = explain_recovery(
        detail, recovery, state=summary["state"], open_decision=decision)
    message = _build_message(
        detail, {"state": summary["state"], "recovery": recovery},
        accepted=_owner_acceptance_status(detail))
    return {
        **summary,
        "goal": mission_payload.get("goal") or detail.get("goal") or summary["title"],
        "source_work": detail.get("source_work") or source_work(graph, binding),
        "planning_conversation_id": detail.get("conversation_id"),
        "current_action": _current_action(decision),
        "limit_recovery": (
            decision.get("limit_recovery")
            if decision is not None and decision.get("kind") == "engine_reroute"
            else None),
        "approval_specification": specification if awaiting_approval else None,
        "specification": specification,
        "chronology": _chronology(events),
        "proof_spine": proof_spine,
        "outcome_receipt": outcome_receipt,
        "result_action": _result_action(
            summary["state"], proof_spine, detail.get("pull_request_url")),
        "stage_progress": stage_progress,
        "proof": {
            "mission_digest": detail.get("mission_digest"),
            "base_commit": repository_payload.get("base_commit"),
            "candidate_revision": _candidate_revision(
                detail, evidence, review, events),
            "verification": verification,
            "review": review if isinstance(review, Mapping) else None,
            "delivery_url": detail.get("pull_request_url"),
            # The current renderer receives proof as its close-out context.
            "outcome_receipt": outcome_receipt,
        },
        "recovery": recovery,
        "message": message,
        "start_ready": (
            raw_state == "APPROVED" and decision is None and not start_waiting
        ),
        "start_waiting": start_waiting,
        "operator": {
            "mission_id": mission_id,
            "raw_state": detail.get("state"),
            "displayed_state": detail.get("displayed_state"),
            "engine": engine,
            "run_id": detail.get("run_id"),
            "blocked_reason": detail.get("blocked_reason"),
            "admission": detail.get("admission"),
            "events": list(events) if isinstance(events, list) else [],
            "story": list(detail.get("story") or []),
        },
    }


class BuildProduct:
    """Bounded Build list/detail facade over canonical Mission records."""

    def __init__(self, service: MissionService):
        self.service = service

    @staticmethod
    def parse_limit(value: object = None) -> int:
        return product_core.parse_limit(
            value, error=BuildProductError, code="build.limit_invalid",
            default=BUILD_DEFAULT_LIMIT, maximum=BUILD_MAX_LIMIT)

    def list(self, *, limit: object = None,
             cursor: object = None) -> dict[str, Any]:
        bounded = self.parse_limit(limit)
        try:
            page = self.service.mission_summary_page(
                limit=bounded, cursor=cursor,
                include_closed_without_merge=True)
        except MissionPageError as exc:
            raise BuildProductError(
                "build.limit_invalid", str(exc.detail or exc)) from None
        decisions = _resolved_decisions(
            self.service.open_decisions(), self.service.graph)
        rows = [
            project_build_summary(
                row,
                open_decision=decisions.get(
                    str(row.get("mission_id") or "")),
            )
            for row in page.get("missions") or []
        ]
        from .build_delivery import project_summary
        for row, projected in zip(page.get('missions') or [], rows):
            project_summary(self.service, row, projected)
        return {"builds": fold_build_lineage(rows),
                "pagination": dict(page.get("pagination") or {})}

    def get(self, mission_id: str) -> dict[str, Any]:
        try:
            detail = self.service.show(mission_id)
        except (KeyError, ServiceError):
            raise BuildProductError(
                "build.not_found", "Build does not exist") from None
        view = project_build_detail(
            detail,
            open_decisions=self.service.open_decisions(),
            graph=self.service.graph,
        )
        view["intent_trace"] = project_intent_trace(
            self.service.graph, mission_id, detail)
        acceptance = view["intent_trace"].setdefault("owner_acceptance", {})
        acceptance["status"] = _owner_acceptance_status(detail, view["intent_trace"])
        if acceptance["status"] != "not_recorded" or detail.get("superseded_by"):
            acceptance["eligible"] = False
        if view["outcome_receipt"]:
            for level in view["outcome_receipt"]["proof_levels"]:
                if level["key"] == "accepted":
                    level["status"] = acceptance["status"]
        from .protected_acceptance_view import project as protected_view,proof_row
        protected=protected_view(self.service,detail)
        if protected is not None:
            view['protected_acceptance']=protected
            view['proof_spine'].append(proof_row(protected))
            if protected['binding']!='current' and view.get('approval_specification'):
                view['approval_specification']['complete']=False
                view['approval_specification']['problems'].append('protected_acceptance')
        from .build_delivery import view as delivery_view, destination
        view['delivery_action'] = delivery_view(self.service, detail)
        if view['delivery_action']['remaining']:
            view['state_detail'] = 'Candidate evidence is separate from delivery. Still needed: ' + ', '.join(view['delivery_action']['remaining']) + '.'
            if detail.get('state') == 'MERGED':
                view.update(state=READY_TO_REVIEW, activity_label='Ready to publish')
        target = destination(self.service, detail.get('mission') or {})
        if target and target.get('work_url') and view['delivery_action']['action']:
            view['result_action'] = {'kind': 'open_delivered_change', 'label': 'Continue delivery in web',
                'url': target['work_url'] + '#/builds/' + mission_id}
        if view['delivery_action']['complete'] and view['delivery_action']['endpoint'] == 'live':
            published = self.service._receipt_for(detail['run_id'], 'deploy')
            url = str(published.payload.get('url') or '') if published else ''
            if url.startswith(('https://', 'http://')):
                view['result_action'] = {'kind': 'open_delivered_change', 'label': 'Open live result', 'url': url}
        view['message'] = _build_message(
            detail, view, accepted=acceptance['status'],
            remaining=view['delivery_action']['remaining'])
        return view
